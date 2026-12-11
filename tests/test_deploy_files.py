# -*- coding: utf-8 -*-
"""The real deployment files in this repo: `deploy/friday/serve.json` (friday's deploy config) + `deploy/friday/ecosystem.config.js` (pm2 declaration).

- serve.json loads, is self-consistent, and its resident profile / allowlist is the chosen setup (expected values hand-written:
  changing it is deliberate, so update this test with it); ⛔ no plaintext keys;
- the ecosystem derives only the two resident apps from serve.json (plus an auto-update cron app when the resident profile is Strata),
  and the proxy's shutdown drain window `PROXY_DRAIN_S + PROXY_CUT_GRACE_S` < pm2's `kill_timeout`
  (otherwise pm2 SIGKILLs first and not a single notification gets written). kill_timeout is evaluated from the **real** ecosystem
  (node, HOME swapped for a temp dir), ⛔ never copied by hand into the test.
- every app's `filter_env` includes the Claude session family (name list `nodebin.SESSION_ENV_TOKENS`); the "frozen or not" check looks at both layers.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

from local_llm._internal import nodebin as N  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import deploycfg as D  # noqa: E402

FRIDAY = os.path.join(REPO, "deploy", "friday", "serve.json")
ECO = os.path.join(REPO, "deploy", "friday", "ecosystem.config.js")


def test_friday_deploy_loads_and_is_the_owner_picked_setup(tmp_path):
    """Name the Break: the resident profile changes (switched to Qwen4-35B-A3B-oQ8e / oMLX on 2026-12-05, vision-capable) /
    model and cache not on the external volume / the Strata background auto-update cron is gone / the allowlist gains a host
    (MacBook .160) or loses one / the host's own address is not allowlisted -> red."""
    d = D.load(FRIDAY, home=str(tmp_path))
    assert (d.machine, d.lan_addr, d.proxy_port, d.engine_port, d.embed_port) == ("friday", "10.0.0.9", 18080, 18081, 18082)
    assert (d.model.id, d.profile.name, d.profile.vision) == ("qwen4-35b-a3b-oq8e", "omlx-metal", True)
    assert d.engine_dirs() == {
        "model_dir": "/Volumes/Models/omlx/models",
        "base_path": "/Volumes/Models/omlx/base",
        "cache_dir": "/Volumes/Models/omlx/cache",
        "cache_max_size": "512GB",
    }
    assert d.venv_bin == str(tmp_path / "venvs" / "omlx" / "bin")
    assert d.strata_root == str(tmp_path / ".local" / "share" / "strata")
    assert d.strata_data_dir == "/Volumes/Models/strata"
    assert d.strata_update_cron == "20 4,16 * * *"
    assert d.notify_cmd == (str(tmp_path / ".local" / "bin" / "notify-cli"), "dm", "--markdown", "@{file}")
    assert d.embed_model.name == "qwen3-embedding-0.6b"
    assert d.allowed() == ("10.0.0.6", "10.0.0.8", "10.0.0.9", "127.0.0.1")
    assert D.problems(d) == []
    assert d.caller_names(with_probe=False) == ("work", "gideon") and d.probe_callers() == ("isolation-probe", "probe-bg")
    assert d.caller_default_priority() == {"work": "background", "gideon": "interactive",
                                           "isolation-probe": "interactive", "probe-bg": "background"}
    assert d.callers["gideon"].handoff is True and d.callers["work"].hash_refresh_cmd is not None
    assert d.embed_callers() == ("work", "gideon") and d.callers["gideon"].embed.default == "document"
    assert (d.engine_app, d.proxy_app) == ("local-llm-engine", "local-llm-proxy")
    assert [a for a, _ in d.pf_probes] == ["server-remote", "rusty", "nas"]
    assert ("nas", "10.0.0.5") in d.pf_probes and "10.0.0.5" not in d.allowed()   # nas stands in for "must be blocked"


def test_friday_deploy_carries_no_plaintext_fields():
    """⛔ No plaintext keys in the deploy config (only where the hash files live / how to refresh them).
    Name the Break: someone adds `"key": "..."` -> red."""
    bad = {"key", "secret", "value", "api_key", "token", "sha256"}

    def walk(o, where):
        if isinstance(o, dict):
            for k, v in o.items():
                assert k not in bad, where + "." + k
                walk(v, where + "." + k)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, "%s[%d]" % (where, i))
    walk(json.load(open(FRIDAY, encoding="utf-8")), "serve.json")


def _eval_ecosystem(home):
    node = shutil.which("node")
    if not node:
        pytest.skip("no node: cannot evaluate the ecosystem file")
    js = ("const m=require(process.argv[1]);process.stdout.write('\\n'+JSON.stringify((m.apps||[]).map(a=>({name:a.name,"
          "args:a.args,script:a.script,interpreter:a.interpreter,cwd:a.cwd,kill_timeout:a.kill_timeout,env:a.env,"
          "autorestart:a.autorestart,cron_restart:a.cron_restart,filter_env:a.filter_env})))+'\\n')")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home)}
    r = subprocess.run([node, "-e", js, ECO], capture_output=True, text=True, env=env, timeout=60, cwd=str(home))
    assert r.returncode == 0, r.stderr
    return {a["name"]: a for a in json.loads([ln for ln in r.stdout.splitlines() if ln.strip()][-1])}


def test_ecosystem_declares_the_two_resident_apps_and_the_strata_update_cron(tmp_path):
    """Resident engine is Strata (serve.json has a strata block) -> one extra cron app runs the auto-update and exits.
    Name the Break: the update app is made resident (autorestart: upgrades every few seconds) / cron does not follow
    serve.json / the engine or proxy becomes a cron app -> red."""
    apps = _eval_ecosystem(tmp_path)
    assert sorted(apps) == ["local-llm-engine", "local-llm-engine-update", "local-llm-proxy"]
    assert apps["local-llm-engine"]["args"] == ["serve", "engine", "--config", FRIDAY]
    assert apps["local-llm-proxy"]["args"] == ["serve", "proxy", "--config", FRIDAY]
    assert apps["local-llm-engine-update"]["args"] == ["serve", "engine-update", "--config", FRIDAY, "--apply", "--json"]
    for a in apps.values():
        assert a["script"] == os.path.join(str(tmp_path), "Work", "Auto", "local_llm", "bin", "local-llm")
        assert a["cwd"] == os.path.join(str(tmp_path), "Work", "Auto", "local_llm")
        assert a["interpreter"] == os.path.join(str(tmp_path), ".pyenv", "versions", "3.13.14", "bin", "python3.13")
        assert a["env"] == {"LOCAL_LLM_DEPLOY": FRIDAY}
    assert apps["local-llm-engine"]["autorestart"] is True and apps["local-llm-proxy"]["autorestart"] is True
    assert apps["local-llm-engine"].get("cron_restart") is None and apps["local-llm-proxy"].get("cron_restart") is None
    assert apps["local-llm-engine-update"]["autorestart"] is False
    assert apps["local-llm-engine-update"]["cron_restart"] == "20 4,16 * * *"


#: The 13 session-family key names actually found frozen on local-llm-engine / -proxy on friday (inspected 2026-11-01, key names only).
FROZEN_ON_FRIDAY = ("AI_AGENT", "CLAUDECODE", "CLAUDE_CODE_AGENT", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT",
                    "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                    "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR", "CLAUDE_EFFORT", "CLAUDE_PID")
#: Keys in that same env the services must keep (real key names from the same inspection).
KEEP_ON_FRIDAY = ("PATH", "HOME", "LANG", "USER", "TMPDIR", "PYTHONUNBUFFERED", "SHELL", "LOGNAME")
#: The dev harness's dispatch-session markers (its `PM2_ONLY_EXACT`): restarting a resident app from a dispatch session
#: freezes them in; `_DIR` is the override key for the output location.
DISPATCH_MARKERS = ("HARNESS_AUTODEV_DISPATCH", "HARNESS_AUTODEV_DISPATCH_DIR")


def _pm2_filters(filter_env, key):
    """pm2 7.1.0 `lib/Common.js::filterEnv` rule: drop the key if `key.includes(token)` for any token."""
    return any(t in key for t in filter_env)


def test_ecosystem_filters_the_claude_session_family_from_every_app(tmp_path):
    """Run `pm2 start` once from a Claude session and the session variables stay frozen on the resident apps forever.
    Name the Break: some app's filter_env lacks the session family / misses a name (one of the 13 real keys or a dispatch
    marker slips through) / the JS copy drifts from `nodebin.SESSION_ENV_TOKENS` / the original LOCAL_LLM_ / QWEN_SERVE_
    are lost / the filter is too wide and drops PATH or HOME -> red."""
    want = ["CLAUDE_CONFIG_DIR", "CLAUDECODE", "AI_AGENT", "CLAUDE_EFFORT", "CLAUDE_PID", "CLAUDE_CODE",
            "ANTHROPIC_API_KEY", "HARNESS_CLAUDE_API_LEG", "HARNESS_CLAUDE_API_SITE", "HARNESS_CLAUDE_API_SINCE",
            "HARNESS_CLAUDE_API_KEYSHA", "HARNESS_AUTODEV_DISPATCH"]   # hand-written = the dev harness's PM2_FILTER_TOKENS (2026-11-02)
    assert list(N.SESSION_ENV_TOKENS) == want
    apps = _eval_ecosystem(tmp_path)
    for name, a in apps.items():
        fe = a["filter_env"]
        assert fe == ["LOCAL_LLM_", "QWEN_SERVE_"] + want, (name, fe)
        assert [k for k in FROZEN_ON_FRIDAY + DISPATCH_MARKERS if not _pm2_filters(fe, k)] == [], name
        assert [k for k in KEEP_ON_FRIDAY if _pm2_filters(fe, k)] == [], name
    assert [k for k in FROZEN_ON_FRIDAY + DISPATCH_MARKERS if not N.is_session_key(k)] == []
    assert [k for k in KEEP_ON_FRIDAY if N.is_session_key(k)] == []


def test_frozen_session_keys_look_at_both_layers_of_pm2_env():
    """pm2 restarts "merge, never delete": after `--update-env` a key may be gone from `pm2_env.env` but still sit in the
    top-level `pm2_env`, and the new child still gets it.
    Name the Break: only looking at `pm2_env.env` (judged clean after a deploy) / printing the values too (they include
    messaging tokens) -> red."""
    proc = {"name": "local-llm-proxy", "pm2_env": {"CLAUDE_PID": "4242", "PATH": "/usr/bin", "status": "online",
                                                   "axm_monitor": {}, "env": {"CLAUDECODE": "1", "HOME": "/h"}}}
    assert N.frozen_session_keys(proc) == ["CLAUDECODE", "CLAUDE_PID"]
    assert N.frozen_session_keys({"name": "x", "pm2_env": {"env": {"PATH": "/usr/bin"}}}) == []
    assert N.frozen_session_keys({"name": "x"}) == []


def test_drain_window_fits_inside_pm2s_kill_timeout_for_the_proxy(tmp_path):
    kt = _eval_ecosystem(tmp_path)["local-llm-proxy"]["kill_timeout"]
    assert isinstance(kt, int) and C.PROXY_DRAIN_S + C.PROXY_CUT_GRACE_S < kt / 1000.0, (kt, C.PROXY_DRAIN_S)
