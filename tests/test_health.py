# -*- coding: utf-8 -*-
"""Host health check (`serve/health.py`): verdict `judge` (pure function), drift of the running engine's command line /
settings, per-tick verdict `tick_state` / self-healing `tick`, alert text, collection `collect` (pm2 stubbed; process
command line / engine settings go through the real path to local loopback).

The deploy config comes from `helpers.make_deploy` (host testhost, pm2 apps t-engine / t-proxy, all in a temp dir).
Expected values hand-written.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import free_port, make_deploy  # noqa: E402
from local_llm._internal import rows as R  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import health as H  # noqa: E402

KEYS_OK = {"engine_key": True, "callers": {"work": {"hash": True, "handoff_pending": False},
                                           "gideon": {"hash": True, "handoff_pending": False}}}
PROBE_OK = {"ok": True, "http": 200, "body": {"ok": True, "engine": {"status": "healthy"}}}
PM2_OK = {"t-engine": "online", "t-proxy": "online"}

#: Verbatim `ps -o command=` on friday 2026-10-21 (32K window then, no --max-num-seqs / --prefill-step-size).
_LIVE = ("/Users/user/venvs/qwen/bin/python3 /Users/user/venvs/qwen/bin/mlx_vlm.server --model /Users/user/models/"
         "Qwen3.8-27B-8bit --host 127.0.0.1 --port 18081 --max-kv-size 32768 --draft-model /Users/user/models/"
         "Qwen3.8-27B-DFlash2 --draft-kind dflash")
#: Engine command line of the current declaration (vlm-dflash2, HOME=/Users/user), hand-copied (same facts as tests/test_engines.py).
WANT_VLM_DFLASH2 = ["/Users/user/venvs/qwen/bin/mlx_vlm.server", "--model", "/Users/user/models/Qwen3.8-27B-8bit",
                    "--host", "127.0.0.1", "--port", "18081", "--max-kv-size", "65536", "--max-num-seqs", "1",
                    "--prefill-step-size", "512", "--draft-model", "/Users/user/models/Qwen3.8-27B-DFlash2",
                    "--draft-kind", "dflash"]
#: `current` of the running engine's `GET /v1/settings` (APC fields only), hand-copied from a 2026-10-22 friday measurement:
#: the default profile and the 8 entries / 12GB profile.
_SETTINGS_DEFAULT = {"apc_enabled": True, "apc_disk_enabled": False, "apc_checkpoint_entries": 2,
                     "apc_memory_max_gb": None, "apc_num_blocks": 2048}
_SETTINGS_E3 = {"apc_enabled": True, "apc_disk_enabled": False, "apc_checkpoint_entries": 8, "apc_memory_max_gb": 12,
                "apc_num_blocks": 2048}
SETTINGS_WANT = {"apc_enabled": True, "apc_disk_enabled": False, "apc_checkpoint_entries": 8, "apc_memory_max_gb": 12.0}


@pytest.fixture
def dep(tmp_path):
    return make_deploy(tmp_path)


def _judge(dep, **kw):
    base = dict(deploy=dep, pm2=PM2_OK, keys=KEYS_OK, probe=PROBE_OK)
    base.update(kw)
    return H.judge(**base)


def _by(rows):
    return {(r.subject, r.facet): r for r in rows}


# ═══════════ judge ═══════════
def test_judge_without_a_deploy_cannot_judge():
    """(Ported from "no host name, no verdict".) Name the Break: keeps judging when the deploy config is unreadable
    (reports a pile of fake DRIFT from empty values) -> red."""
    rows = H.judge(deploy=None, deploy_err="deploy config /x is not valid JSON", pm2={}, keys={}, probe=None)
    assert [(r.subject, r.facet, r.verdict) for r in rows] == [("serve", "deploy", R.UNJUDGEABLE)]
    assert "is not valid JSON" in rows[0].why


def test_judge_all_good_is_ok_with_exactly_the_five_rows(dep):
    rows = _judge(dep)
    assert [(r.subject, r.facet) for r in rows] == [("serve", "deploy"), ("serve", "keys"), ("t-engine", "pm2"),
                                                    ("t-proxy", "pm2"), ("t-proxy", "healthz")]
    assert R.status(rows) == R.STATUS_OK and all(r.verdict == R.MATCH for r in rows)
    assert rows[0].want == "qwen3.8-27b-8bit / vlm-dflash2"


def test_judge_deploy_problems_are_drift_with_where(tmp_path):
    rows = _judge(make_deploy(tmp_path, engine_profile="vlm"))
    r = _by(rows)[("serve", "deploy")]
    assert r.verdict == R.DRIFT and "32768" in r.got and r.fix.startswith("on testhost: ")


def test_judge_missing_hashes_and_engine_key_are_drift_with_a_paste_command(dep, tmp_path):
    """Name the Break: missing hashes reported OK / the fix does not say which host or give a paste-ready init command -> red."""
    keys = {"engine_key": False, "callers": {"work": {"hash": True}, "gideon": {"hash": False}}}
    r = _by(_judge(dep, keys=keys))[("serve", "keys")]
    assert r.verdict == R.DRIFT and r.got == "missing engine key, hash of gideon"
    repo, cfg = os.path.join(str(tmp_path), "local_llm"), os.path.join(str(tmp_path), "serve.json")
    assert r.fix.startswith("on testhost: cd " + repo + " && bin/local-llm serve keys init --config " + cfg)
    assert "keys set-hash --caller <name>" in r.fix


def test_judge_handoff_not_yet_taken_is_pending(dep, tmp_path):
    keys = {"engine_key": True, "callers": {"work": {"hash": True}, "gideon": {"hash": True, "handoff_pending": True}}}
    r = _by(_judge(dep, keys=keys))[("serve", "keys")]
    assert r.verdict == R.PENDING and "gideon" in r.got and os.path.join(str(tmp_path), "keys") in r.why


def test_judge_missing_app_and_dead_proxy_are_drift_with_paste_commands(dep, tmp_path):
    rows = _judge(dep, pm2={"t-engine": "online"}, probe={"ok": False, "http": None, "error": "ConnectionRefusedError"})
    by = _by(rows)
    assert by[("t-proxy", "pm2")].verdict == R.DRIFT and by[("t-proxy", "pm2")].got == "(not registered)"
    repo, cfg = os.path.join(str(tmp_path), "local_llm"), os.path.join(str(tmp_path), "serve.json")
    assert by[("t-proxy", "pm2")].fix == \
        "on testhost: cd " + repo + " && pm2 start deploy/testhost/ecosystem.config.js && pm2 save"
    hz = by[("t-proxy", "healthz")]
    assert hz.verdict == R.DRIFT and hz.got == "ConnectionRefusedError" and hz.why.startswith("proxy unreachable")
    assert hz.fix == "on testhost: cd " + repo + " && bin/local-llm health --json --config " + cfg
    unk = _judge(dep, pm2=None)
    assert [r.verdict for r in unk if r.facet == "pm2"] == [R.UNJUDGEABLE, R.UNJUDGEABLE]


def test_judge_proxy_answering_but_engine_down_is_drift(dep):
    probe = {"ok": False, "http": 503, "body": {"ok": False, "engine": {"reachable": False}}}
    r = _by(_judge(dep, probe=probe))[("t-proxy", "healthz")]
    assert r.verdict == R.DRIFT and r.got == "http 503" and r.why.startswith("proxy up, engine unhealthy")
    assert _by(_judge(dep, probe=None))[("t-proxy", "healthz")].verdict == R.UNJUDGEABLE


# ── the running engine's command line ──
def test_argv_drift_names_exactly_what_the_running_engine_lacks():
    want = ["/v/bin/mlx_vlm.server", "--model", "/Users/user/models/Qwen3.8-27B-8bit", "--host", "127.0.0.1",
            "--max-num-seqs", "1", "--draft-kind", "dflash"]
    assert H.argv_drift(_LIVE, want) == ["--max-num-seqs 1"]
    assert H.argv_drift(_LIVE + " --max-num-seqs 1", want) == []
    assert H.argv_drift(_LIVE.replace("dflash", "eagle") + " --max-num-seqs 1", want) == ["--draft-kind dflash"]
    # dspark's key is in argv: its value is ignored on both sides and never printed
    ds = ["/v/bin/mlx-dspark", "serve", "--api-key", "<key>", "--no-thinking"]
    assert H.argv_drift("/v/bin/python3 /v/bin/mlx-dspark serve --api-key REALKEY --no-thinking", ds) == []
    assert H.argv_drift("/v/bin/python3 /v/bin/mlx-dspark serve --api-key REALKEY", ds) == ["--no-thinking"]


def test_argv_extra_names_what_the_declaration_dropped_but_the_engine_still_has():
    """Args removed from the declaration but still on the running engine -> previously reported "consistent".
    Name the Break: only checks missing args / treats the interpreter or entry script as args / prints the key value -> red."""
    live_now = _LIVE + " --max-num-seqs 1 --prefill-step-size 512"
    assert H.argv_extra(live_now, WANT_VLM_DFLASH2) == []
    assert H.argv_extra(live_now + " --log-level DEBUG --trust-remote-code", WANT_VLM_DFLASH2) == \
        ["--log-level DEBUG", "--trust-remote-code"]
    assert H.argv_extra("/v/bin/python3 /v/bin/x --api-key REALKEY", ["/v/bin/x"]) == ["--api-key"]


def test_judge_reports_a_stale_engine_argv_as_pending_with_a_paste_command(dep):
    base = dict(engine_want=WANT_VLM_DFLASH2)
    rows = [r for r in _judge(dep, engine_cmdline=_LIVE, **base) if r.facet == "argv"]
    assert len(rows) == 1 and rows[0].verdict == R.PENDING and "--max-num-seqs 1" in rows[0].got
    assert rows[0].fix == "on testhost: pm2 restart t-engine"
    live_now = _LIVE.replace("--max-kv-size 32768", "--max-kv-size 65536") + " --max-num-seqs 1 --prefill-step-size 512"
    assert [r.verdict for r in _judge(dep, engine_cmdline=live_now, **base) if r.facet == "argv"] == [R.MATCH]
    k32 = [r for r in _judge(dep, engine_cmdline=_LIVE + " --max-num-seqs 1 --prefill-step-size 512", **base)
           if r.facet == "argv"]
    assert [r.verdict for r in k32] == [R.PENDING] and "--max-kv-size 65536" in k32[0].got
    old = [r for r in _judge(dep, engine_cmdline=live_now.replace(" --prefill-step-size 512", ""), **base)
           if r.facet == "argv"]
    assert [r.verdict for r in old] == [R.PENDING] and "--prefill-step-size 512" in old[0].got
    more = [r for r in _judge(dep, engine_cmdline=live_now + " --log-level DEBUG", **base) if r.facet == "argv"]
    assert [r.verdict for r in more] == [R.PENDING] and "extra --log-level DEBUG" in more[0].got
    unk = [r for r in _judge(dep, engine_cmdline=None, **base) if r.facet == "argv"]
    assert [r.verdict for r in unk] == [R.UNJUDGEABLE]
    stopped = _judge(dep, pm2={"t-engine": "stopped", "t-proxy": "online"}, engine_cmdline=None, **base)
    assert [r for r in stopped if r.facet == "argv"] == []


# ── the running engine's settings (APC passed via env) ──
def test_settings_drift_compares_by_value_and_names_each_mismatch():
    """Name the Break: compares as strings (engine returns 12, declared 12.0 -> fake drift) / a field missing on the
    running engine not reported / True confused with 1 -> red."""
    assert H.settings_drift(_SETTINGS_E3, SETTINGS_WANT) == []
    assert H.settings_drift(_SETTINGS_DEFAULT, SETTINGS_WANT) == \
        ["apc_checkpoint_entries=2 (declared 8)", "apc_memory_max_gb=None (declared 12.0)"]
    assert H.settings_drift({"apc_disk_enabled": False, "apc_checkpoint_entries": 8, "apc_memory_max_gb": 12},
                            SETTINGS_WANT) == ["apc_enabled=<missing> (declared True)"]
    assert H.settings_drift(dict(_SETTINGS_E3, apc_enabled=1), SETTINGS_WANT) == ["apc_enabled=1 (declared True)"]


def test_judge_reports_engine_settings_left_from_the_old_declaration_as_pending(dep):
    base = dict(engine_settings_want=SETTINGS_WANT)
    stale = [r for r in _judge(dep, engine_settings=_SETTINGS_DEFAULT, **base) if r.facet == "settings"]
    assert [r.verdict for r in stale] == [R.PENDING] and "apc_checkpoint_entries=2" in stale[0].got
    assert stale[0].fix == "on testhost: pm2 restart t-engine"
    assert [r.verdict for r in _judge(dep, engine_settings=_SETTINGS_E3, **base) if r.facet == "settings"] == [R.MATCH]
    assert [r.verdict for r in _judge(dep, engine_settings=None, **base) if r.facet == "settings"] == [R.UNJUDGEABLE]
    stopped = _judge(dep, pm2={"t-engine": "stopped", "t-proxy": "online"}, engine_settings=None, **base)
    assert [r for r in stopped if r.facet == "settings"] == []
    nocheck = _judge(dep, engine_settings=None, engine_settings_want={})        # dspark profile: no /v1/settings, nothing to compare
    assert [r for r in nocheck if r.facet == "settings"] == []


def test_summary_line_counts_and_carries_the_fixes(dep, tmp_path):
    rows = _judge(dep, pm2={"t-engine": "online"})
    st, line = H.summary_line(rows)
    assert st == "DRIFT" and line.startswith("[local-llm] DRIFT [ok=4 pending=0 drift=1 unknown=0] ")
    assert "‖ fix: on testhost: cd " + os.path.join(str(tmp_path), "local_llm") + " && pm2 start" in line
    assert H.summary_line(_judge(dep))[1] == ("[local-llm] OK [ok=5 pending=0 drift=0 unknown=0] "
                                              "deploy config consistent, keys complete, both processes running, "
                                              "proxy and engine answering")


# ═══════════ per-tick verdict / self-healing / alert text ═══════════
def _facts(pm2, probe=PROBE_OK):
    return {"pm2": pm2, "probe": probe}


def test_tick_state_quiet_when_pm2_unknown_not_deployed_or_stopped_by_hand(dep):
    """⛔ Three cases are neither reported nor touched. Name the Break: an undeployed host reports failing every tick /
    something stopped by hand gets revived by self-healing -> red."""
    assert H.tick_state(dep, _facts(None)) == (H.T_UNKNOWN, "cannot read pm2", [])
    assert H.tick_state(dep, _facts({})) == (H.T_NOT_DEPLOYED, "", [])
    assert H.tick_state(dep, _facts({"something-else": "online"})) == (H.T_NOT_DEPLOYED, "", [])
    bad = {"ok": False, "error": "refused"}
    assert H.tick_state(dep, _facts({"t-engine": "stopped", "t-proxy": "online"}, bad)) == (H.T_STOPPED, "", [])


def test_tick_state_errored_app_is_failing_and_listed_for_healing(dep):
    word, why, heal = H.tick_state(dep, _facts({"t-engine": "errored", "t-proxy": "online"}, {"ok": False}))
    assert word == H.T_FAILING and heal == ["t-engine"] and "t-engine crash loop" in why
    word, why, heal = H.tick_state(dep, _facts({"t-engine": "online"}))
    assert word == H.T_FAILING and heal == [] and "t-proxy not in pm2" in why
    word, why, heal = H.tick_state(dep, _facts({"t-engine": "launching", "t-proxy": "online"}))
    assert word == H.T_FAILING and heal == [] and "t-engine status launching" in why


def test_tick_state_unhealthy_probe_is_failing_and_healthy_is_ok(dep):
    word, why, heal = H.tick_state(dep, _facts(PM2_OK, {"ok": False, "http": None, "error": "refused"}))
    assert word == H.T_FAILING and why.startswith("proxy / engine unhealthy: proxy unreachable") and heal == []
    assert H.tick_state(dep, _facts(PM2_OK)) == (H.T_OK, "", [])


def _with_queue(queue):
    return _facts(PM2_OK, {"ok": True, "http": 200, "body": {"ok": True, "engine": {"status": "healthy"}, "queue": queue}})


def test_tick_sees_a_slot_held_too_long_and_a_starving_caller(dep):
    """Proxy / engine both answer 200, but a slot is held by one request / background keeps starving. Expected values
    hand-written: limit 900s, 901s must be reported, 899s not.
    Name the Break: tick_state ignores the snapshot / comparison inverted / starved list ignored -> red."""
    calm = {"slots": 1, "running": [{"caller": "work", "priority": "background", "age_s": 899.0}], "starved": [],
            "waiting": {}}
    assert H.tick_state(dep, _with_queue(calm))[0] == H.T_OK
    stuck = dict(calm, running=[{"caller": "gideon", "priority": "interactive", "age_s": 901.0}])
    word, why, heal = H.tick_state(dep, _with_queue(stuck))
    assert word == H.T_FAILING and "gideon/interactive" in why and "901s" in why and heal == []
    hungry = dict(calm, starved=["work"])
    word, why, _ = H.tick_state(dep, _with_queue(hungry))
    assert word == H.T_FAILING and "starving" in why and "work" in why
    assert H.sched_problems({"queue": "garbage"}) == [] and H.sched_problems(None) == []


def test_stall_alert_tracks_the_window_by_hand():
    """First-token floor: 20s + window / 200 tok/s (`client.core`), plus a 60s margin. 64K: 20 + 327.68 + 60 = 407.68;
    32K: 20 + 163.84 + 60 = 243.84.
    Name the Break: a hard-coded number (does not follow window changes) / no margin."""
    assert abs(H.stall_alert_s(65536) - 407.68) < 1e-6
    assert abs(H.stall_alert_s(32768) - 243.84) < 1e-6


def test_a_long_agent_stream_that_keeps_producing_is_not_stuck_but_a_silent_one_is():
    """A legitimate agent request with ~64K input + 8192 output holds a slot for ~870s (barely under being reported stuck
    at > 900s). Streaming is now judged by "time without a byte". Name the Break: streaming also judged by hold time only /
    idle ignored / comparison inverted / no hard cap."""
    stall = 407.68
    long_ok = [{"caller": "work", "priority": "background", "stream": True, "age_s": 1500.0, "idle_s": 2.0}]
    assert H.sched_problems({"queue": {"running": long_ok}}, stall_s=stall) == []
    silent = [{"caller": "work", "priority": "background", "stream": True, "age_s": 420.0, "idle_s": 410.0}]
    got = H.sched_problems({"queue": {"running": silent}}, stall_s=stall)
    assert len(got) == 1 and "no byte for 410s" in got[0] and "work/background" in got[0]
    runaway = [{"caller": "work", "priority": "batch", "stream": True, "age_s": 3601.0, "idle_s": 1.0}]
    assert "3601s" in H.sched_problems({"queue": {"running": runaway}}, stall_s=stall)[0]
    non_stream = [{"caller": "gideon", "priority": "interactive", "stream": False, "age_s": 901.0, "idle_s": 901.0}]
    assert "901s" in H.sched_problems({"queue": {"running": non_stream}}, stall_s=stall)[0]
    assert H.sched_problems({"queue": {"running": long_ok}}) != [], "no stall_s (old call style) = judged by hold time as before"


def test_tick_state_uses_the_deploy_window_for_stalls(dep):
    """tick_state turns the deploy config's window into stall_s and passes it down. Name the Break: tick_state does not
    pass it -> legitimate long streams are reported stuck as before."""
    ok = {"slots": 1, "running": [{"caller": "work", "priority": "background", "stream": True, "age_s": 1200.0,
                                   "idle_s": 3.0}], "starved": [], "waiting": {}}
    assert H.tick_state(dep, _with_queue(ok))[0] == H.T_OK


def test_tick_heals_errored_apps_and_writes_an_alert_with_where_and_paste_commands(dep):
    """(Ported from the self-heal + text half of "errored: self-heal first, then escalate"; the sustained-failure gate
    belongs to the operator.)
    Name the Break: no self-heal first / the text does not say which host or give a restart command -> red."""
    healed = []
    out = H.tick(dep, _facts({"t-engine": "errored", "t-proxy": "online"}, {"ok": False}),
                 heal=lambda apps: healed.append(list(apps)) or True)
    assert healed == [["t-engine"]] and out["word"] == H.T_FAILING and out["heal_ok"] is True
    text = out["alert_text"]
    assert text.splitlines()[0].startswith("The local model service on testhost (local_llm: qwen3.8-27b-8bit / vlm-dflash2)")
    assert "on testhost: pm2 restart t-engine t-proxy" in text
    assert "one more pm2 restart per tick of the errored t-engine" in text
    ok = H.tick(dep, _facts(PM2_OK), heal=lambda apps: pytest.fail("no self-healing when healthy"))
    assert ok == {"word": H.T_OK, "why": "", "healed": [], "would_heal": [], "heal_ok": None, "alert_text": ""}


def test_stuck_slot_alert_text_says_restart_only_the_proxy(dep):
    stuck = _with_queue({"slots": 1, "running": [{"caller": "work", "priority": "background", "age_s": 5000.0}],
                         "starved": [], "waiting": {"gideon": {"interactive": 1}}})
    out = H.tick(dep, stuck, heal=lambda a: pytest.fail("a held slot is not fixed by pm2 self-healing"))
    assert out["word"] == H.T_FAILING
    assert "on testhost: pm2 restart t-proxy" in out["alert_text"] and "body.queue" in out["alert_text"]


# ═══════════ probes / timeouts ═══════════
def test_probe_timeout_outlasts_the_proxys_own_engine_timeout(monkeypatch):
    """The timeout for probing the proxy's `/healthz` is derived from the proxy's engine-check timeout (x 3).
    Name the Break: an independent number / equal to the engine timeout -> red."""
    assert H.probe_timeout_s() > C.ENGINE_HEALTH_TIMEOUT_S
    monkeypatch.setattr(C, "ENGINE_HEALTH_TIMEOUT_S", 7.0)
    assert H.probe_timeout_s() == 21.0


def test_probe_proxy_on_a_closed_port_is_an_error_not_an_exception():
    got = H.probe_proxy("http://127.0.0.1:%d/healthz" % free_port(), timeout=2)
    assert got["ok"] is False and got["http"] is None and "ConnectionRefusedError" in got["error"]
    assert H.render_probe(got).startswith("proxy unreachable: ")
    assert H.render_probe(PROBE_OK).startswith("OK proxy and engine both up (engine status=healthy")


class _SettingsEngine:
    """Only answers `GET /v1/settings` (requires the engine key)."""

    def __init__(self, key, current):
        class Hd(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                ok = self.headers.get("Authorization") == "Bearer " + key and self.path == "/v1/settings"
                body = json.dumps({"current": current}).encode() if ok else b"{}"
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def test_engine_settings_reads_current_with_the_engine_key(tmp_path):
    eng = _SettingsEngine("EK", _SETTINGS_E3)
    try:
        dep = make_deploy(tmp_path, engine_port=eng.srv.server_address[1])
        assert H.engine_settings(dep, "EK") == _SETTINGS_E3
        assert H.engine_settings(dep, "wrong") is None
        assert H.engine_settings(dep, "") is None
    finally:
        eng.close()


def test_collect_gathers_pm2_cmdline_keys_want_and_probe(tmp_path, monkeypatch):
    """pm2 stubbed (engine pid = this test process, command line via the real `ps`); nobody on the proxy port -> the probe
    says "unreachable"; engine settings -> unreadable without the engine key.
    Name the Break: collect does not take the pid by the deploy config's app name / does not hand the current declaration
    to the check -> red."""
    proxy_port, engine_port = free_port(), free_port()
    dep = make_deploy(tmp_path, proxy_port=proxy_port, engine_port=engine_port, embed_port=free_port())
    jl = [{"name": "t-engine", "pid": os.getpid(), "pm2_env": {"status": "online"}},
          {"name": "t-proxy", "pid": 0, "pm2_env": {"status": "online"}},
          {"name": "unrelated", "pid": 1, "pm2_env": {"status": "online"}}]
    monkeypatch.setattr(H, "pm2_jlist", lambda: jl)
    facts = H.collect(dep)
    assert facts["pm2"] == {"t-engine": "online", "t-proxy": "online", "unrelated": "online"}
    assert "python" in facts["engine_cmdline"].lower()
    home = str(tmp_path)
    assert facts["engine_want"] == [
        os.path.join(home, "venvs", "llm", "bin", "mlx_vlm.server"), "--model",
        os.path.join(home, "models", "Qwen3.8-27B-8bit"), "--host", "127.0.0.1", "--port", str(engine_port),
        "--max-kv-size", "65536", "--max-num-seqs", "1", "--prefill-step-size", "512",
        "--draft-model", os.path.join(home, "models", "Qwen3.8-27B-DFlash2"), "--draft-kind", "dflash"]
    assert facts["engine_settings_want"] == SETTINGS_WANT and facts["engine_settings"] is None
    assert facts["keys"]["engine_key"] is False and set(facts["keys"]["callers"]) == {"work", "gideon"}
    assert facts["probe"]["ok"] is False and "ConnectionRefusedError" in facts["probe"]["error"]


def test_engine_cmdline_without_a_pid_is_unknown():
    assert H.engine_cmdline(None, "t-engine") is None
    assert H.engine_cmdline([{"name": "t-engine", "pid": 0}], "t-engine") is None
    assert H.engine_cmdline([{"name": "other", "pid": os.getpid()}], "t-engine") is None


def test_pm2_statuses_shape():
    assert H.pm2_statuses(None) is None
    assert H.pm2_statuses([{"name": "a", "pm2_env": {"status": "online"}}, {"pm2_env": {}}]) == {"a": "online"}


def test_tick_without_heal_never_claims_it_restarted_anything(dep):
    """`serve check --tick` (without --heal) judges only. Break: `healed` still lists apps / the alert says "already
    restarted with pm2" -- the operator would then believe the self-healing leg ran (it never restarted anything)."""
    out = H.tick(dep, _facts({"t-engine": "errored", "t-proxy": "online"}, {"ok": False}), heal=None)
    assert out["word"] == "failing"
    assert out["healed"] == [] and out["heal_ok"] is None
    assert out["would_heal"] == ["t-engine"]
    assert "one more pm2 restart" not in out["alert_text"]


SESSION_ENV = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "dead-session", "CLAUDE_CODE_MESSAGING_TOKEN": "t0k",
               "CLAUDE_PID": "4242", "AI_AGENT": "1", "CLAUDE_EFFORT": "high", "CLAUDE_CONFIG_DIR": "/x/.claude_all",
               "HARNESS_AUTODEV_DISPATCH": "20261102-0740-x"}          # dispatch-session marker: stripped at the pm2 boundary too


@pytest.mark.parametrize("which", ["restart", "jlist"])
def test_pm2_is_run_without_the_claude_session_family(monkeypatch, which):
    """When this repo runs pm2 itself (the per-tick self-heal `pm2 restart`, the health check's `pm2 jlist` -- which starts
    the daemon if it is not running), the env handed to pm2 must not carry the Claude session family (a check / self-heal
    started from a Claude session would carry them into pm2).
    Name the Break: `nodebin.node_env` does not strip the session family / these two no longer start pm2 via `node_env` -> red."""
    for k, v in SESSION_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LOCAL_LLM_KEEP_ME", "yes")
    seen = []

    class _Done:
        returncode, stdout = 0, "[]"

    def fake_run(argv, **kw):
        seen.append((list(argv), dict(kw.get("env") or {})))
        return _Done()
    monkeypatch.setattr(H.subprocess, "run", fake_run)
    if which == "restart":
        assert H.pm2_restart(["t-proxy"]) is True
    else:
        assert H.pm2_jlist() == []
    (argv, env), = seen
    assert argv[1:] == (["restart", "t-proxy"] if which == "restart" else ["jlist"])
    assert sorted(k for k in env if k in SESSION_ENV) == []
    assert env.get("LOCAL_LLM_KEEP_ME") == "yes" and env.get("PATH")



# ═══════════ files written before engine start (Strata's run config) ═══════════
def test_files_drift_compares_parsed_json_and_names_the_keys():
    """Name the Break: byte comparison (any whitespace / key-order change reports) / missing file treated as consistent /
    does not name the differing keys -> red."""
    want = {"/r/install/local-llm-m.json": json.dumps({"a": 1, "b": [1, 2], "cwd": "/r/terminal/0.1.71"})}
    assert H.files_drift(want, {"/r/install/local-llm-m.json": '{"b": [1, 2],\n "a": 1, "cwd": "/r/terminal/0.1.71"}'}) == []
    assert H.files_drift(want, {"/r/install/local-llm-m.json": '{"a": 1, "b": [1, 2], "cwd": "/r/terminal/0.1.70"}'}) == [
        "local-llm-m.json: cwd differ"]
    assert H.files_drift(want, {"/r/install/local-llm-m.json": None}) == ["/r/install/local-llm-m.json missing"]


def test_judge_config_row_is_pending_when_the_run_config_changed(dep):
    """The file the engine read at start differs from the current declaration (Control upgraded / profile changed,
    engine not restarted) -> PENDING + restart command; consistent -> MATCH; engines without files (mlx) get no such row.
    Name the Break: reported as DRIFT (would trigger an alert) / the row is missing -> red."""
    want = {"/r/x.json": '{"cwd": "/r/terminal/0.1.71"}'}
    rows = _by(_judge(dep, engine_files_want=want, engine_files={"/r/x.json": '{"cwd": "/r/terminal/0.1.70"}'}))
    r = rows[("t-engine", "config")]
    assert r.verdict == R.PENDING and "pm2 restart t-engine" in r.fix and "cwd" in r.got
    rows = _by(_judge(dep, engine_files_want=want, engine_files={"/r/x.json": '{"cwd": "/r/terminal/0.1.71"}'}))
    assert rows[("t-engine", "config")].verdict == R.MATCH
    assert ("t-engine", "config") not in _by(_judge(dep))


def test_judge_argv_and_live_settings_for_engines_that_setproctitle(dep):
    """After start, oMLX's `setproctitle("omlx-server")` overwrites the `ps` command line:
    - process title equals `engine_ps_title` and the 7 non-sensitive settings match -> MATCH;
    - process title is still the old engine (e.g. strata) -> argv row PENDING;
    - one CLI arg (e.g. memory_guard_tier) drifted -> settings row PENDING.
    Name the Break: ignore `engine_ps_title` and run `argv_drift` on `"omlx-server"` -> PENDING reported forever -> red."""
    want_sw = {"host": "127.0.0.1", "port": 18081, "model_dir": "/m", "memory_guard_tier": "balanced",
               "max_concurrent_requests": 1, "ssd_cache_dir": "/c", "hf_cache_enabled": False}
    rows = _by(_judge(dep, engine_cmdline="omlx-server", engine_want=["/v/bin/omlx", "serve", "--headless"],
                      engine_ps_title="omlx-server", engine_settings_want=want_sw, engine_settings=dict(want_sw)))
    assert rows[("t-engine", "argv")].verdict == R.MATCH
    assert rows[("t-engine", "settings")].verdict == R.MATCH

    old_proc = _by(_judge(dep, engine_cmdline="/s/python3 /s/server.py --engine strata",
                          engine_want=["/v/bin/omlx", "serve", "--headless"], engine_ps_title="omlx-server"))
    assert old_proc[("t-engine", "argv")].verdict == R.PENDING and "pm2 restart t-engine" in old_proc[("t-engine", "argv")].fix

    drifted = _by(_judge(dep, engine_cmdline="omlx-server", engine_want=["/v/bin/omlx", "serve", "--headless"],
                         engine_ps_title="omlx-server", engine_settings_want=want_sw,
                         engine_settings=dict(want_sw, memory_guard_tier="safe")))
    assert drifted[("t-engine", "settings")].verdict == R.PENDING and "memory_guard_tier" in drifted[("t-engine", "settings")].got


def test_judge_checks_update_schedule_in_pm2_or_launchd_when_strata_configured(tmp_path):
    """With a `strata` block in the deploy config, the check must verify `<engine_app>-update` is registered in pm2 or
    macOS launchd:
    - present in pm2 (including a stopped cron) -> MATCH;
    - launchd has the same name or `.<app>` (e.g. `io.example.timer.t-engine-update`) -> MATCH;
    - missing from both -> DRIFT (prevents scheduled upgrades from silently stopping);
    - neither readable -> UNJUDGEABLE.
    Name the Break: registration not checked (still green after deleting from both pm2 and launchd) / only pm2 accepted,
    so a launchd-managed job is misreported as DRIFT -> red."""
    from helpers import omlx_deploy_dict  # noqa: PLC0415
    raw = omlx_deploy_dict(with_strata=True)
    dep_s = make_deploy(tmp_path, **{k: raw[k] for k in ("model", "engine_profile", "venv", "omlx", "strata")})

    assert H.parse_launchctl_list("PID\tStatus\tLabel\n-\t0\tio.example.timer.t-engine-update\n") == (
        "io.example.timer.t-engine-update",)

    in_pm2 = _by(_judge(dep_s, pm2={**PM2_OK, "t-engine-update": "stopped"}, launchd_labels=()))
    assert in_pm2[("t-engine-update", "schedule")].verdict == R.MATCH
    assert "pm2" in in_pm2[("t-engine-update", "schedule")].got

    in_ld = _by(_judge(dep_s, pm2=PM2_OK, launchd_labels=("com.PM2", "io.example.timer.t-engine-update")))
    assert in_ld[("t-engine-update", "schedule")].verdict == R.MATCH
    assert "launchd" in in_ld[("t-engine-update", "schedule")].got

    missing = _by(_judge(dep_s, pm2=PM2_OK, launchd_labels=("com.PM2",)))
    assert missing[("t-engine-update", "schedule")].verdict == R.DRIFT
    assert "t-engine-update" in missing[("t-engine-update", "schedule")].fix

    unk = _by(_judge(dep_s, pm2=None, launchd_labels=None))
    assert unk[("t-engine-update", "schedule")].verdict == R.UNJUDGEABLE
