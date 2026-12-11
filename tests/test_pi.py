# -*- coding: utf-8 -*-
"""`local_llm.agent.pi.{config,runner,install}` + `_internal.{proctree,nodebin}` -- Pi config / argv / shutdown / pinned install.
Ported from the **generic** Pi-client parts of the dev harness's Pi tests
(the code-review QA orchestration stays in the harness). No real Pi / npm: the Pi process is a fake script and npm an injected stand-in. Each test states the "change that turns it red".
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm._internal import nodebin, proctree  # noqa: E402
from local_llm.agent.pi import config as PC  # noqa: E402
from local_llm.agent.pi import install as PI  # noqa: E402
from local_llm.agent.pi import runner as PR  # noqa: E402
from local_llm.client import capabilities as CAPS  # noqa: E402


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    t_end = time.monotonic() + timeout
    while _alive(pid) and time.monotonic() < t_end:
        time.sleep(0.05)
    return not _alive(pid)


# ══ config ══════════════════════════════════════════════════════════════════════════════
def test_pi_config_keeps_the_key_out_and_reads_the_model_facts_from_the_server(tmp_path):
    """Change that turns it red: a literal key in the config (real key in a Pi file) / window or thinking levels hard-coded instead of read from server capabilities / Pi levels the server rejects mapped through
    (engine 500) / telemetry cannot be turned off."""
    caps = CAPS.parse(LS.caps_dict(tmp_path))
    files = PC.config_files(relay_base_url="http://127.0.0.1:1/v1", token_env="PI_RELAY_TOKEN", caps=caps)
    prov = files["models.json"]["providers"][PC.PROVIDER]
    assert prov["apiKey"] == "$PI_RELAY_TOKEN" and prov["baseUrl"] == "http://127.0.0.1:1/v1"
    assert prov["compat"]["thinkingFormat"] == "qwen" and prov["compat"]["maxTokensField"] == "max_tokens"
    m = prov["models"][0]
    assert (m["id"], m["contextWindow"], m["maxTokens"], m["reasoning"]) == ("qwen3.8-27b-8bit", 65536, 8192, True)
    assert m["thinkingLevelMap"] == {"minimal": None, "low": "low", "medium": "medium", "high": None, "xhigh": "xhigh",
                                     "max": None}
    assert m["input"] == ["text", "image"]
    s = files["settings.json"]
    assert s["enableInstallTelemetry"] is False and s["enableAnalytics"] is False
    assert s["compaction"]["reserveTokens"] == 16384 and s["retry"]["maxRetries"] == 10     # 8192 + 8192
    no_vision = PC.config_files(relay_base_url="http://127.0.0.1:1/v1", token_env="T", caps=caps, vision=False,
                                model_id="alias", max_tokens=1000)
    nm = no_vision["models.json"]["providers"][PC.PROVIDER]["models"][0]
    assert nm["input"] == ["text"] and nm["id"] == "alias" and nm["name"] == "qwen3.8-27b-8bit"
    assert no_vision["settings.json"]["compaction"]["reserveTokens"] == 9192                 # max(8192, 1000 + 8192)


def test_write_config_puts_both_files_in_the_agent_dir(tmp_path):
    caps = CAPS.parse(LS.caps_dict(tmp_path))
    out = PC.write_config(str(tmp_path / "agent"), relay_base_url="http://127.0.0.1:1/v1", token_env="T", caps=caps)
    assert out == {"models.json": str(tmp_path / "agent" / "models.json"),
                   "settings.json": str(tmp_path / "agent" / "settings.json")}
    with open(out["models.json"], encoding="utf-8") as fh:
        prov = json.load(fh)["providers"]["local"]
    assert (prov["baseUrl"], prov["apiKey"], prov["models"][0]["contextWindow"]) == ("http://127.0.0.1:1/v1", "$T", 65536)
    with open(out["settings.json"], encoding="utf-8") as fh:
        assert json.load(fh)["compaction"]["reserveTokens"] == 16384


# ══ argv / env ═══════════════════════════════════════════════════════════════════════════
def test_argv_isolates_the_run_and_only_opens_the_tools_asked_for():
    """Change that turns it red: isolation flags lost (Pi discovers local extensions / skills / MCP / sessions) / an empty tool list passed through (Pi treats empty as everything) /
    --tools written even for tools=None (multi-step read / write / run commands need Pi's built-in set)."""
    a = PR.argv(node="/n", cli="/c.js", model_id="m1", thinking="medium", prompt="do it",
                system_prompt_file="/s.md", extensions=("/e1.ts", "/e2.ts"))
    for flag in ("--no-session", "-ne", "--no-mcp", "-ns", "-np", "-nc", "-na", "--offline"):
        assert flag in a
    assert a[:4] == ["/n", "/c.js", "--mode", "json"] and a[-1] == "do it"
    assert "--tools" not in a
    assert [a[i + 1] for i, x in enumerate(a) if x == "-e"] == ["/e1.ts", "/e2.ts"]
    assert a[a.index("--model") + 1] == "local/m1" and a[a.index("--thinking") + 1] == "medium"
    assert a[a.index("--system-prompt") + 1] == "/s.md"
    only = PR.argv(node="/n", cli="/c.js", model_id="m1", thinking="off", prompt="p", tools=["browser_click", "finish"])
    assert only[only.index("--tools") + 1] == "browser_click,finish" and "--system-prompt" not in only
    with pytest.raises(ValueError):
        PR.argv(node="/n", cli="/c.js", model_id="m1", thinking="off", prompt="p", tools=[])


def test_env_strips_cloud_credentials_and_points_pi_at_this_runs_config():
    """Change that turns it red: not stripping `ANTHROPIC_*` / `OPENAI_*` / `CLAUDE_CODE_*` / `CLAUDE_CONFIG_DIR` (this round might leak to cloud models) /
    token not placed under its env name / node directory not prepended to PATH."""
    base = {"HOME": "/h", "PATH": "/usr/bin", "ANTHROPIC_API_KEY": "x", "OPENAI_BASE_URL": "y", "CLAUDE_CODE_FOO": "z",
            "CLAUDE_CONFIG_DIR": "/c", "KEEP_ME": "1"}
    e = PR.env_for(agent_dir="/a", node="/opt/node/bin/node", token_env="PI_RELAY_TOKEN", token="tok", base=base,
                   extra={"KEEP_ME": "2"})
    assert not {"ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "CLAUDE_CODE_FOO", "CLAUDE_CONFIG_DIR"} & set(e)
    assert (e["PI_CODING_AGENT_DIR"], e["PI_OFFLINE"], e["PI_TELEMETRY"], e["PI_SKIP_VERSION_CHECK"]) == ("/a", "1", "0", "1")
    assert e["PI_RELAY_TOKEN"] == "tok" and e["HOME"] == "/h" and e["KEEP_ME"] == "2"
    assert e["PATH"] == "/opt/node/bin" + os.pathsep + "/usr/bin"


# ══ EventStats ══════════════════════════════════════════════════════════════════════════
def test_event_stats_summary():
    st = PR.EventStats()
    for ev in ({"type": "turn_start"}, {"type": "tool_execution_start", "toolName": "browser_click"},
               {"type": "auto_retry_start"}, {"type": "auto_retry_end", "success": False, "finalError": "503"},
               {"type": "auto_retry_end", "success": True},
               {"type": "compaction_start"},
               {"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                                   "errorMessage": "boom", "usage": {"input": 5, "output": 2}}},
               {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                   "usage": {"input": 7, "output": "x"}}},
               {"type": "message_end", "message": {"role": "user", "usage": {"input": 100}}},
               {"type": "extension_error", "error": "ext died"},
               {"type": "agent_settled", "aborted": True}):
        st.feed(ev)
    s = st.summary()
    assert (s["turns"], s["tool_calls"], s["retries"], s["compactions"]) == (1, 1, 1, 1)
    assert s["settled"] and s["aborted"] and s["last_stop"] == "stop"
    assert s["usage"] == {"input": 12, "output": 2}
    assert s["errors"] == ["retries exhausted: 503", "boom", "extension: ext died"]


# ══ runner.run (shutdown) ═══════════════════════════════════════════════════════════════
def _fake_pi(d, body):
    p = os.path.join(d, "fakepi.py")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("import json, sys, time, subprocess\n" + body)
    return [sys.executable, p]


def test_run_kills_on_deadline_including_children(tmp_path):
    """Change that turns it red: ignoring the wall clock / killing only Pi itself without the process group -> a stuck Pi (and its children) hangs forever."""
    d = str(tmp_path)
    marker = os.path.join(d, "child.pid")
    cmd = _fake_pi(d, "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                      "open(%r, 'w').write(str(c.pid))\n"
                      "print(json.dumps({'type': 'turn_start'}), flush=True)\ntime.sleep(60)\n" % marker)
    t0 = time.time()
    r = PR.run(cmd, env=dict(os.environ), cwd=d, events_path=os.path.join(d, "ev.jsonl"),
               deadline=time.time() + 1.5, should_stop=lambda: False, cancel=threading.Event())
    assert r["killed"] and r["why_killed"] == "wall-clock budget exhausted" and r["started"] and time.time() - t0 < 30
    assert r["stats"]["turns"] == 1
    with open(marker, encoding="utf-8") as fh:
        child = int(fh.read())
    assert _wait_dead(child), "Pi's child process was not reaped with it"


def test_run_honours_cancel_and_the_callers_stop(tmp_path, monkeypatch):
    """Change that turns it red: the cancel signal / the caller's "stop" not seen -> on SIGTERM Pi keeps running until the wall clock; killing right after "stop" without a grace period."""
    monkeypatch.setattr(PR, "STOP_GRACE_S", 0.6)
    d = str(tmp_path)
    cmd = _fake_pi(d, "time.sleep(60)\n")
    ev = threading.Event()
    threading.Timer(0.5, ev.set).start()
    r = PR.run(cmd, env=dict(os.environ), cwd=d, events_path=os.path.join(d, "e.jsonl"),
               deadline=time.time() + 60, should_stop=lambda: False, cancel=ev)
    assert r["killed"] and r["why_killed"] == "cancelled"
    t0 = time.time()
    r = PR.run(cmd, env=dict(os.environ), cwd=d, events_path=os.path.join(d, "e2.jsonl"),
               deadline=time.time() + 60, should_stop=lambda: True, cancel=threading.Event())
    assert r["killed"] and r["why_killed"] == "caller asked it to stop" and time.time() - t0 >= 0.6


def test_run_filters_noisy_events_and_keeps_unparsable_lines(tmp_path):
    d = str(tmp_path)
    cmd = _fake_pi(d, "for t in ('message_update','turn_start','tool_execution_update','agent_settled'):\n"
                      "    print(json.dumps({'type': t}), flush=True)\n"
                      "print('not json', flush=True)\nsys.stderr.write('warn line\\n')\n")
    evp = os.path.join(d, "ev.jsonl")
    r = PR.run(cmd, env=dict(os.environ), cwd=d, events_path=evp, deadline=time.time() + 30,
               should_stop=lambda: False, cancel=threading.Event())
    with open(evp, encoding="utf-8") as fh:
        rows = [json.loads(x) for x in fh]
    assert r["rc"] == 0 and not r["killed"] and r["stats"]["settled"]
    assert [x["type"] for x in rows] == ["turn_start", "agent_settled", "raw"] and rows[-1]["line"] == "not json"
    assert "warn line" in r["stderr_tail"]


def test_pi_not_started_after_cancel(monkeypatch):
    """Change that turns it red: starting Pi before checking cancel -> a useless Pi process started after cancellation."""
    def boom(*a, **k):
        raise AssertionError("Pi must not start after cancellation")
    monkeypatch.setattr(PR.subprocess, "Popen", boom)
    ev = threading.Event()
    ev.set()
    r = PR.run(["node", "cli.js"], env={}, cwd=".", events_path=os.devnull, deadline=time.time() + 60,
               should_stop=lambda: False, cancel=ev)
    assert r["started"] is False and r["rc"] is None and r["why_killed"] == "cancelled before start"


def test_pi_that_cannot_start_is_reported_not_raised(tmp_path):
    r = PR.run([str(tmp_path / "no-such-node"), "cli.js"], env={}, cwd=str(tmp_path), events_path=os.devnull,
               deadline=time.time() + 5, should_stop=lambda: False, cancel=threading.Event())
    assert r["started"] is False and r["rc"] == 127 and "cannot start Pi" in r["stderr_tail"]


# ══ install (pinned / self-heal / cancellable) ══════════════════════════════════════════════════
def _fake_node(tmp_path, version=PI.PI_VERSION):
    """A fake node: `node <cli> --version` prints the version (`usable` only looks at that)."""
    p = tmp_path / "bin" / "node"
    p.parent.mkdir(exist_ok=True)
    p.write_text("#!/bin/sh\necho %s\n" % version, encoding="utf-8")
    p.chmod(0o755)
    return str(p)


def _install_files(home, version=PI.PI_VERSION):
    pkg = os.path.join(home, "node_modules", "@earendil-works", "pi-coding-agent")
    os.makedirs(os.path.join(pkg, "dist", "bundle"), exist_ok=True)
    with open(os.path.join(pkg, "package.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": version}, fh)
    with open(os.path.join(pkg, "dist", "bundle", "cli.js"), "w", encoding="utf-8") as fh:
        fh.write("// cli\n")


def test_pi_home_is_pinned_per_version_and_overridable():
    assert PI.pi_home({}).endswith(os.path.join("local_llm", "pi", "1.4.0"))
    assert PI.pi_home({PI.HOME_ENV: "/tmp/pi-x"}) == "/tmp/pi-x"


def test_already_installed_pi_is_used_without_lock_or_npm(tmp_path, monkeypatch):
    home = str(tmp_path / "pi")
    _install_files(home)
    monkeypatch.setattr(PI.nodebin, "find", lambda name: _fake_node(tmp_path))
    monkeypatch.setattr(PI.proctree, "run", lambda *a, **k: pytest.fail("ran npm although already installed"))
    r = PI.ensure(home=home)
    assert r["ok"] and not r["installed_now"] and r["version"] == "1.4.0"
    assert r["cli"] == os.path.join(home, "node_modules", "@earendil-works", "pi-coding-agent", "dist", "bundle", "cli.js")
    assert not os.path.exists(os.path.join(home, ".install.lock"))


def test_wrong_version_is_reinstalled_from_a_clean_slate(tmp_path, monkeypatch):
    """Another version installed -> clear the leftovers, npm installs the pinned version; verify it is usable afterwards. Change that turns it red: version not checked (old one used) / half-installed leftovers kept /
    npm version not pinned."""
    home = str(tmp_path / "pi")
    _install_files(home, version="1.3.9")
    stale = os.path.join(home, "node_modules", "leftover.txt")
    open(stale, "w").close()
    monkeypatch.setattr(PI.nodebin, "find", lambda name: _fake_node(tmp_path))
    calls = []

    def npm(argv, **kw):
        calls.append((list(argv), os.path.exists(stale), kw.get("cancel")))
        _install_files(home)
        return {"rc": 0, "started": True, "cancelled": False, "timed_out": False, "out_tail": "", "err_tail": ""}
    monkeypatch.setattr(PI.proctree, "run", npm)
    ev = threading.Event()
    r = PI.ensure(home=home, cancel=ev)
    assert r["ok"] and r["installed_now"] and len(calls) == 1
    argv, stale_present, cancel = calls[0]
    assert argv[0] == str(tmp_path / "bin" / "npm") and argv[-1] == "@earendil-works/pi-coding-agent@1.4.0"
    assert "--prefix" in argv and argv[argv.index("--prefix") + 1] == home
    assert stale_present is False and cancel is ev


def test_failed_or_timed_out_npm_is_reported_with_its_output(tmp_path, monkeypatch):
    home = str(tmp_path / "pi")
    monkeypatch.setattr(PI.nodebin, "find", lambda name: _fake_node(tmp_path))
    monkeypatch.setattr(PI.proctree, "run", lambda *a, **k: {"rc": 1, "started": True, "err_tail": "E404 not found",
                                                              "out_tail": ""})
    r = PI.ensure(home=home)
    assert not r["ok"] and "rc=1" in r["why"] and "E404" in r["why"] and not r["cancelled"]
    monkeypatch.setattr(PI.proctree, "run", lambda *a, **k: {"rc": -15, "started": True, "timed_out": True,
                                                              "err_tail": "slow", "out_tail": "", "cleanup": "term"})
    r = PI.ensure(home=home)
    assert not r["ok"] and "timed out" in r["why"] and r["cleanup"] == "term"


def test_no_node_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(PI.nodebin, "find", lambda name: None)
    r = PI.ensure(home="/nonexistent/pi")
    assert r["ok"] is False and "node" in r["why"]


def test_pi_install_lock_wait_is_cancellable(tmp_path, monkeypatch):
    """Change that turns it red: a blocking LOCK_EX for the install lock -> while another process holds it, cancel cannot stop the wait; or npm still started after cancel;
    cancel not passed down while npm runs / a cancellation not reported as such."""
    home = str(tmp_path / "pi")
    os.makedirs(home)
    monkeypatch.setattr(PI.nodebin, "find", lambda name: "/fake/bin/node")
    monkeypatch.setattr(PI, "LOCK_WAIT_S", 5)        # if cancel is ignored it ends as "timeout" after 5s (red) instead of hanging for 17 minutes
    calls = []
    monkeypatch.setattr(PI.proctree, "run", lambda *a, **k: calls.append((a, k)) or {"rc": 0})
    holder = open(os.path.join(home, ".install.lock"), "w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        ev = threading.Event()
        threading.Timer(0.3, ev.set).start()
        t0 = time.monotonic()
        r = PI.ensure(env={PI.HOME_ENV: home}, cancel=ev)
        assert r["ok"] is False and r["cancelled"] is True and "install lock" in r["why"], r
        assert time.monotonic() - t0 < 4 and calls == []
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    monkeypatch.setattr(PI.proctree, "run", lambda *a, **k: calls.append(k.get("cancel")) or {
        "rc": -15, "cancelled": True, "started": True, "err_tail": "", "cleanup": "term"})
    ev2 = threading.Event()
    r = PI.ensure(env={PI.HOME_ENV: home}, cancel=ev2)
    assert calls == [ev2] and r["cancelled"] is True and r["cleanup"] == "term" and "killed mid-run" in r["why"], r


def test_lock_wait_times_out_instead_of_hanging(tmp_path):
    with open(tmp_path / "lock", "w") as holder, open(tmp_path / "lock", "w") as other:
        fcntl.flock(holder, fcntl.LOCK_EX)
        t0 = time.monotonic()
        assert PI._lock_with_cancel(other, wait_s=0.3, poll_s=0.05) == "timeout"
        assert time.monotonic() - t0 < 2
        fcntl.flock(holder, fcntl.LOCK_UN)
        assert PI._lock_with_cancel(other, wait_s=0.3, poll_s=0.05) == "ok"


# ══ _internal.proctree / nodebin ═══════════════════════════════════════════════════════
def test_proctree_run_does_not_start_after_cancel_and_reaps_the_group_on_timeout(tmp_path):
    """Change that turns it red: starting the process although cancel was set beforehand / a timeout killing only the direct child (grandchildren started by npm / node orphaned)."""
    ev = threading.Event()
    ev.set()
    got = proctree.run([sys.executable, "-c", "print(1)"], cwd=str(tmp_path), timeout_s=5, cancel=ev)
    assert got["started"] is False and got["cancelled"] is True and got["rc"] is None
    marker = tmp_path / "kid.pid"
    script = ("import subprocess, sys, time\n"
              "k = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              "open(%r, 'w').write(str(k.pid))\nprint('started', flush=True)\ntime.sleep(60)\n" % str(marker))
    got = proctree.run([sys.executable, "-c", script], cwd=str(tmp_path), timeout_s=1.0)
    assert got["started"] and got["timed_out"] and got["cleanup"] in ("term", "kill") and "started" in got["out_tail"]
    assert _wait_dead(int(marker.read_text())), "the timeout only reaped the direct child"
    ok = proctree.run([sys.executable, "-c", "import sys; print('out'); sys.stderr.write('err'); sys.exit(3)"],
                      cwd=str(tmp_path), timeout_s=10)
    assert (ok["rc"], ok["out_tail"].strip(), ok["err_tail"], ok["timed_out"]) == (3, "out", "err", False)


def test_nodebin_prefers_path_then_local_bin_then_the_highest_nvm_version(tmp_path, monkeypatch):
    """Change that turns it red: picking nvm directories by string order ("v24.3.0" sorting after "v24.21.0" is misleading) / falling back to the bare name when none is found."""
    monkeypatch.setattr(nodebin.shutil, "which", lambda name: None)
    for v in ("v24.3.0", "v24.21.0", "v9.9.9"):
        b = tmp_path / ".nvm" / "versions" / "node" / v / "bin"
        b.mkdir(parents=True)
        (b / "node").write_text("", encoding="utf-8")
    assert nodebin.find("node", home=str(tmp_path)) == str(tmp_path / ".nvm/versions/node/v24.21.0/bin/node")
    local = tmp_path / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "node").write_text("#!/bin/sh\n", encoding="utf-8")
    (local / "node").chmod(0o755)
    assert nodebin.find("node", home=str(tmp_path)) == str(local / "node")
    assert nodebin.find("pm2", home=str(tmp_path)) is None
    monkeypatch.setattr(nodebin.shutil, "which", lambda name: "/usr/bin/" + name)
    assert nodebin.find("node", home=str(tmp_path)) == "/usr/bin/node"


def test_nodebin_parse_jlist_skips_banners_and_refuses_garbage():
    assert nodebin.parse_jlist('[{"name": "a"}]') == [{"name": "a"}]
    assert nodebin.parse_jlist(">>>> In-memory PM2 is out-of-date\n[PM2] x\n[{\"name\": \"b\"}]\n") == [{"name": "b"}]
    assert nodebin.parse_jlist("") is None and nodebin.parse_jlist("{}") is None and nodebin.parse_jlist("[oops") is None


def test_ensure_uses_the_callers_node_and_runner_when_given(tmp_path):
    """The caller injects node and the npm runner (it has its own process-tree reaping). Break: injection ignored, still using the library's own node / proctree.run --
    the dev harness would have to keep a parallel copy of ensure."""
    from local_llm.agent.pi import install as PI
    calls = []

    def runner(argv, *, cwd, env, timeout_s, cancel):
        calls.append((argv[0], argv[1], cwd))
        return {"rc": 1, "started": True, "timed_out": False, "cancelled": False, "cleanup": "", "out_tail": "",
                "err_tail": "boom"}
    node = tmp_path / "bin" / "node"
    node.parent.mkdir()
    node.write_text("#!/bin/sh\nexit 1\n")
    node.chmod(0o755)
    res = PI.ensure(home=str(tmp_path / "pi"), node=str(node), runner=runner)
    assert res["ok"] is False and res["node"] == str(node)
    assert calls == [(str(tmp_path / "bin" / "npm"), "install", str(tmp_path / "pi"))]
    assert "boom" in res["why"]
