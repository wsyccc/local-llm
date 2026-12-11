# -*- coding: utf-8 -*-
"""The server CLI (`serve ...` of `local_llm.cli`) run against a temporary deploy config.

- pm2 "absent": PATH narrowed to /usr/bin:/bin, HOME swapped for a temp dir (`nodebin.find` cannot find pm2, `pm2 jlist`
  cannot start -> cannot tell);
- nobody listens on the proxy port -> the health probe says "unreachable"; ⛔ never touches the real pm2 / real services.
- One test goes through the real entry point `bin/local-llm` (subprocess): keys has no path that prints a key.
Expected values hand-written.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import free_port, make_deploy, strata_deploy_dict  # noqa: E402
from local_llm import cli  # noqa: E402
from local_llm.serve import keys as K  # noqa: E402
from local_llm.serve import usage as U  # noqa: E402

PLAIN_G = "gideon-plain-" + "g" * 40


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Temporary host: HOME = tmp, no pm2 on PATH; the deploy config's ports are all free ports nobody listens on."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    dep = make_deploy(tmp_path, proxy_port=free_port(), engine_port=free_port(), embed_port=free_port())
    return dep


def _run(capsys, *argv):
    rc = cli.main(list(argv))
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_serve_check_json_with_pm2_absent_and_nothing_running(host, capsys):
    """Name the Break: unreadable pm2 treated as "not running" (DRIFT) instead of "cannot tell" / missing keys not reported /
    unreachable proxy reported OK -> red."""
    rc, out, _err = _run(capsys, "serve", "check", "--config", host.path, "--json")
    assert rc == 0
    j = json.loads(out)
    assert j["machine"] == "testhost" and j["status"] == "DRIFT"
    rows = [(r["subject"], r["facet"], r["verdict"]) for r in j["rows"]]
    assert rows == [("serve", "deploy", "match"), ("serve", "keys", "drift"), ("t-engine", "pm2", "unjudgeable"),
                    ("t-proxy", "pm2", "unjudgeable"), ("t-proxy", "healthz", "drift")]
    assert j["line"].startswith("[local-llm] DRIFT [ok=1 pending=0 drift=2 unknown=2] ")
    assert "tick" not in j


def test_serve_check_tick_reports_unknown_without_pm2_and_never_heals(host, capsys):
    rc, out, _err = _run(capsys, "serve", "check", "--config", host.path, "--json", "--tick")
    assert rc == 0
    assert json.loads(out)["tick"] == {"word": "unknown", "why": "cannot read pm2", "healed": [], "would_heal": [],
                                       "heal_ok": None, "alert_text": ""}


def test_serve_check_plain_prints_the_one_line_summary(host, capsys):
    rc, out, _err = _run(capsys, "serve", "check", "--config", host.path)
    assert rc == 0 and out.startswith("[local-llm] DRIFT [ok=1 pending=0 drift=2 unknown=2] ") and out.count("\n") == 1


SECRET_TOKEN = "msg-token-" + "z" * 30


def test_serve_pm2_env_unset_sh_names_only_the_session_family(monkeypatch, capsys):
    """`serve pm2-env --unset-sh` is for eval: unsets only the session family, sorted by name; none at all -> `:`.
    Name the Break: also unsets PATH and the like (pm2 then cannot find node) / misses a session-family key / prints
    the values -> red."""
    for k in [k for k in os.environ if "CLAUDE" in k or k in ("AI_AGENT", "ANTHROPIC_API_KEY") or k.startswith("HARNESS_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", SECRET_TOKEN)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    monkeypatch.setenv("HARNESS_AUTODEV_DISPATCH", "20261102-0740-x")      # dispatch-session marker
    rc, out, _err = _run(capsys, "serve", "pm2-env", "--unset-sh")
    assert rc == 0 and out.strip() == "unset CLAUDECODE CLAUDE_CODE_MESSAGING_TOKEN CLAUDE_PID HARNESS_AUTODEV_DISPATCH"
    for k in ("CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDECODE", "CLAUDE_PID", "HARNESS_AUTODEV_DISPATCH"):
        monkeypatch.delenv(k)
    rc, out, _err = _run(capsys, "serve", "pm2-env", "--unset-sh")
    assert rc == 0 and out.strip() == ":"


def test_serve_pm2_env_reports_frozen_session_keys_by_name(host, capsys, monkeypatch):
    """Check whether the session family is frozen on the deploy config's two apps (top-level pm2_env ∪ pm2_env.env).
    rc: 0 clean / 1 frozen / 3 cannot tell.
    Name the Break: dirty reported as clean / the token value printed / unreadable pm2 or a missing app reported as clean /
    the fix command lacks `--only` (with other apps running, `pm2 start <ecosystem>` restarts them and merges the shell's
    env) -> red."""
    from local_llm.serve import health as H  # noqa: PLC0415
    dirty = {"name": "t-engine", "pm2_env": {"CLAUDE_PID": "4242", "PATH": "/usr/bin",
                                             "env": {"CLAUDE_CODE_MESSAGING_TOKEN": SECRET_TOKEN, "HOME": "/h"}}}
    clean = {"name": "t-proxy", "pm2_env": {"PATH": "/usr/bin", "env": {"HOME": "/h"}}}
    monkeypatch.setattr(H, "pm2_jlist", lambda: [dirty, clean])
    rc, out, _err = _run(capsys, "serve", "pm2-env", "--config", host.path, "--json")
    j = json.loads(out)
    assert rc == 1 and j["apps"] == {"t-engine": ["CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_PID"], "t-proxy": []}
    assert j["clean"] is False and SECRET_TOKEN not in out
    assert j["fix"].endswith("pm2 delete t-engine && pm2 start deploy/testhost/ecosystem.config.js --only t-engine "
                             "&& pm2 save")
    rc, out, _err = _run(capsys, "serve", "pm2-env", "--config", host.path)
    assert rc == 1 and SECRET_TOKEN not in out and "t-engine: 2 session-family keys frozen: CLAUDE_CODE_MESSAGING_TOKEN, CLAUDE_PID" in out
    monkeypatch.setattr(H, "pm2_jlist", lambda: [clean, dict(clean, name="t-engine")])
    rc, out, _err = _run(capsys, "serve", "pm2-env", "--config", host.path, "--json")
    assert rc == 0 and json.loads(out)["clean"] is True and json.loads(out)["fix"] == ""
    monkeypatch.setattr(H, "pm2_jlist", lambda: [clean])
    rc, out, _err = _run(capsys, "serve", "pm2-env", "--config", host.path, "--json")
    assert rc == 3 and json.loads(out)["apps"]["t-engine"] is None
    monkeypatch.setattr(H, "pm2_jlist", lambda: None)
    rc, _out, err = _run(capsys, "serve", "pm2-env", "--config", host.path)
    assert rc == 3 and "cannot tell" in err


def test_serve_keys_status_init_and_set_hash(host, capsys):
    """Name the Break: status returns rc 0 while something is missing / after init still missing (work has no hash) but
    reports ok / set-hash prints the whole hash / accepts a probe caller -> red."""
    rc, out, _ = _run(capsys, "serve", "keys", "status", "--config", host.path)
    assert rc == 3 and json.loads(out)["ok"] is False
    rc, out, _ = _run(capsys, "serve", "keys", "init", "--config", host.path)
    j = json.loads(out)
    assert rc == 0 and j["done"]["created"] == ["engine.key", "gideon.key", "gideon.sha256"]
    assert j["status"]["callers"]["gideon"]["handoff_pending"] is True and j["status"]["ok"] is False
    h = "0123456789ABCDEF" * 4                            # uppercase accepted; only the first 8 chars echoed (lowercase)
    rc, out, _ = _run(capsys, "serve", "keys", "set-hash", "--caller", "work", "--sha256", h, "--config", host.path)
    assert rc == 0 and json.loads(out) == {"ok": True, "caller": "work", "sha256_prefix": "01234567"}
    rc, _out, err = _run(capsys, "serve", "keys", "set-hash", "--caller", "isolation-probe", "--sha256", h,
                         "--config", host.path)
    assert rc == 2 and "keys set-hash" in err
    rc, out, _ = _run(capsys, "serve", "keys", "status", "--config", host.path)
    st = json.loads(out)
    assert rc == 0 and st["ok"] is True and set(st["callers"]) == {"work", "gideon"}
    engine_key = K.read_engine_key(host.key_dir)
    handed = open(K.handoff_file(host.key_dir, "gideon"), encoding="utf-8").read().strip()
    assert engine_key not in out and handed not in out


def test_serve_usage_summarizes_the_deploys_usage_dir(host, capsys):
    import datetime as dt
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    U.append(U.day_path(host.usage_dir, "gideon", today), {"status": 200, "duration_ms": 500, "completion_tokens": 3})
    rc, out, _ = _run(capsys, "serve", "usage", "--config", host.path, "--json", "--days", "1")
    assert rc == 0 and json.loads(out)["gideon"]["completion_tokens"] == 3
    rc, out, _ = _run(capsys, "serve", "usage", "--config", host.path)
    assert rc == 0 and out.startswith("gideon: requests 1 (failed 0)")



def test_serve_sched_log_reads_back_the_recent_scheduler_events(host, capsys):
    """Reconstruct after the fact "who held the slots, who starved, who got preempted" (2026-12-02: the proxy log had no
    scheduling records at all). Name the Break: reads the wrong directory / ignores the window -> red."""
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    recent = (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    U.append(U.sched_path(host.usage_dir, old[:10]), {"ts": old, "event": "release", "caller": "gideon",
                                                      "priority": "background", "seq": 1, "held_s": 2.0, "done": True})
    U.append(U.sched_path(host.usage_dir, recent[:10]), {"ts": recent, "event": "starve_start", "caller": "work",
                                                         "priority": "batch", "waited_s": 300.2})
    rc, out, _ = _run(capsys, "serve", "sched-log", "--config", host.path, "--minutes", "60", "--json")
    assert rc == 0 and [e["event"] for e in json.loads(out)] == ["starve_start"]
    rc, out, _ = _run(capsys, "serve", "sched-log", "--config", host.path)
    assert rc == 0 and out.strip() == recent + " starving  work/batch  this demand period has waited 300.2s"
    for bad in ("0", "-5", "nan", "inf", "1e12"):                   # nan always compares False: ⛔ a bare `<= 0` is not validation
        rc, _out, _err = _run(capsys, "serve", "sched-log", "--config", host.path, "--minutes", bad)
        assert rc == 2, bad
    os.remove(U.sched_path(host.usage_dir, recent[:10]))
    os.makedirs(U.sched_path(host.usage_dir, recent[:10]))             # that day's log being unreadable != no events
    rc, _out, err = _run(capsys, "serve", "sched-log", "--config", host.path)
    assert rc == 3 and "cannot read" in err

def test_serve_pf_render_and_selfcheck(host, capsys, tmp_path):
    out_dir = tmp_path / "pf-bundle"
    rc, out, _ = _run(capsys, "serve", "pf", "render", "--out", str(out_dir), "--config", host.path)
    assert rc == 0 and "sudo /bin/sh " + os.path.join(str(tmp_path), "pf-bundle", "install.sh") in out
    assert sorted(os.listdir(out_dir)) == ["example-qwen.pf", "install.sh", "io.example.qwen-pf.plist", "uninstall.sh"]
    rc, _out, err = _run(capsys, "serve", "pf", "render", "--config", host.path)
    assert rc == 2 and "--out" in err
    rc, out, _ = _run(capsys, "serve", "pf", "selfcheck", "--phase", "after", "--json", "--config", host.path)
    j = json.loads(out)                                   # nobody on the proxy / engine ports -> both "must pass" probes are refused
    assert rc == 1 and j["ok"] is False and [r["outcome"] for r in j["results"]] == ["refused", "refused"]


def test_usage_errors_and_bad_configs(host, capsys, tmp_path, monkeypatch):
    """Name the Break: guesses the host name when no deploy config is given / a bad config prints a traceback instead of
    rc 3 -> red."""
    with pytest.raises(SystemExit) as ei:
        cli.main(["serve", "check"])
    assert ei.value.code == 2
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"machine": "x"}), encoding="utf-8")
    monkeypatch.setenv("LOCAL_LLM_DEPLOY", str(bad))
    with pytest.raises(SystemExit) as ei:
        cli.main(["serve", "check"])
    assert ei.value.code == 3
    assert "bad deploy config" in capsys.readouterr().err
    rc, _out, err = _run(capsys, "serve", "bench", "--config", host.path, "--profile", "turbo")
    assert rc == 2 and "--profile" in err
    rc, _out, err = _run(capsys, "serve", "fairness-probe", "--config", host.path, "--seconds", "0")
    assert rc == 2
    assert cli.main([]) == 2


def test_isolation_probe_cli_is_a_precondition_failure_when_the_proxy_is_down(host, capsys):
    rc, out, _ = _run(capsys, "serve", "isolation-probe", "--config", host.path)
    assert rc == 3 and json.loads(out)["precondition"] is True


def test_cli_entrypoint_has_no_path_that_prints_a_key(tmp_path):
    """Design decision: keys are never handed over through a chat => no `keys show`; `keys status` only reports presence.
    Goes through the real entry point bin/local-llm (subprocess).
    Name the Break: add a subcommand that prints a key / status leaks a value -> red."""
    dep = make_deploy(tmp_path)
    engine_key = K.ensure_engine_key(dep.key_dir)
    K.write_hash_file(K.hash_file(dep.key_dir, "gideon"), K.sha256_hex(PLAIN_G))
    with open(K.handoff_file(dep.key_dir, "gideon"), "w", encoding="utf-8") as fh:
        fh.write(PLAIN_G + "\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    exe = [sys.executable, os.path.join(REPO, "bin", "local-llm")]
    r = subprocess.run(exe + ["serve", "keys", "status", "--config", dep.path], capture_output=True, text=True,
                       env=env, timeout=60)
    assert r.returncode == 3, r.stderr                    # work has no hash -> incomplete
    assert engine_key not in r.stdout + r.stderr and PLAIN_G not in r.stdout + r.stderr
    st = json.loads(r.stdout)
    assert st["callers"]["gideon"] == {"hash": True, "fetched_at": None, "source": "file", "handoff_pending": True}
    r = subprocess.run(exe + ["serve", "keys", "show", "--caller", "gideon", "--config", dep.path], capture_output=True,
                       text=True, env=env, timeout=60)
    assert r.returncode == 2 and PLAIN_G not in r.stdout + r.stderr and engine_key not in r.stdout + r.stderr



def test_engine_update_refuses_a_deploy_without_a_strata_block(host, capsys):
    """Name the Break: runs strata update for a deploy without a strata block -> red."""
    rc, _out, err = _run(capsys, "serve", "engine-update", "--config", host.path, "--apply")
    assert rc == 3 and "has no strata block" in err


def test_serve_engine_writes_the_run_config_then_execs_strata(tmp_path, monkeypatch, capsys):
    """`serve engine` (Strata profile): atomically writes the run config before starting, switches to Strata's terminal
    dir, the key goes only into env. Missing model files -> rc 3 naming which one, ⛔ instead of Strata failing halfway up.
    Name the Break: execve without writing the run config / key in argv / starts with files missing -> red."""
    monkeypatch.setenv("HOME", str(tmp_path))
    over = {k: v for k, v in strata_deploy_dict().items() if k in ("model", "engine_profile", "strata")}
    dep = make_deploy(tmp_path, engine_port=free_port(), **over)
    term = tmp_path / "strata" / "terminal" / "0.1.70"
    (term / "python" / "bin").mkdir(parents=True)
    (term / "serve").mkdir()
    py = term / "python" / "bin" / "python3"
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    (term / "serve" / "server.py").write_text("")
    os.symlink(str(term), str(tmp_path / "strata" / "terminal" / "current"))
    rc, _out, err = _run(capsys, "serve", "engine", "--config", dep.path)
    assert rc == 3 and "Inkling-2-Mini-SQv2-20.strata" in err
    data = tmp_path / "models-ext" / "strata"
    for rel in ("models/inkling-2-mini/Inkling-2-Mini-SQv2-20.strata", "models/inkling-2-mini/Inkling-2-Mini-Vision-v2.strata"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("")
    (data / "packs" / "inkling-2-mini-sq-20" / "tokenizer").mkdir(parents=True)
    seen = {}

    def fake_execve(path, argv, env):
        seen.update(path=path, argv=argv, env=env, cwd=os.getcwd())
        raise SystemExit(0)
    monkeypatch.setattr(os, "execve", fake_execve)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["serve", "engine", "--config", dep.path])
    cfg = json.loads((tmp_path / "strata" / "install" / "local-llm-inkling-2-mini-sq20.json").read_text())
    assert cfg["port"] == dep.engine_port and cfg["reasoning_effort"] == "none" and cfg["cwd"] == str(term)
    assert seen["path"] == str(py) and seen["cwd"] == os.path.realpath(str(term))
    key = seen["env"]["STRATA_API_KEY"]
    assert key and key not in " ".join(seen["argv"]) and "--config" in seen["argv"]



def _strata_host_with_two_controls(tmp_path, monkeypatch):
    """Temporary Strata deploy + all model files present + two complete Control versions (A, B). `control_now` is replaced
    by "answer A the first time, B afterwards" = someone ran `strata update` and moved the pointer mid-start.
    -> `(deploy, A, B)`."""
    from local_llm.engines import strata_inkling as SI  # noqa: PLC0415
    monkeypatch.setenv("HOME", str(tmp_path))
    over = {k: v for k, v in strata_deploy_dict().items() if k in ("model", "engine_profile", "strata")}
    dep = make_deploy(tmp_path, engine_port=free_port(), **over)
    dirs = []
    for v in ("0.1.72", "0.1.73"):
        c = tmp_path / "strata" / "components" / "control" / v
        (c / "python" / "bin").mkdir(parents=True)
        (c / "serve").mkdir()
        (c / "python" / "bin" / "python3").write_text("#!/bin/sh\n")
        (c / "python" / "bin" / "python3").chmod(0o755)
        (c / "serve" / "server.py").write_text("")
        dirs.append(str(c))
    data = tmp_path / "models-ext" / "strata"
    for rel in ("models/inkling-2-mini/Inkling-2-Mini-SQv2-20.strata", "models/inkling-2-mini/Inkling-2-Mini-Vision-v2.strata"):
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        (data / rel).write_text("")
    (data / "packs" / "inkling-2-mini-sq-20" / "tokenizer").mkdir(parents=True)
    asked = []

    def control_now(root, io=None):
        asked.append(root)
        d = dirs[0] if len(asked) == 1 else dirs[1]
        return SI.Control(d, os.path.basename(d), "components")
    monkeypatch.setattr(SI, "control_now", control_now)
    return dep, dirs[0], dirs[1]


def test_serve_engine_resolves_the_strata_control_once(tmp_path, monkeypatch):
    """`serve engine` resolves the Control exactly once per engine start (`engines.pin_dirs`): the execve interpreter /
    server.py, the run config's cwd and the process working dir are the same version.
    Name the Break: `cmd_engine` does not pin (argv / files / workdir each computed separately) -> a pointer move midway
    starts a mix of two versions -> red."""
    dep, a, _b = _strata_host_with_two_controls(tmp_path, monkeypatch)
    seen = {}

    def fake_execve(path, argv, env):
        seen.update(path=path, argv=argv, cwd=os.getcwd())
        raise SystemExit(0)
    monkeypatch.setattr(os, "execve", fake_execve)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["serve", "engine", "--config", dep.path])
    cfg = json.loads((tmp_path / "strata" / "install" / "local-llm-inkling-2-mini-sq20.json").read_text())
    assert seen["path"] == a + "/python/bin/python3" and seen["argv"][1] == a + "/serve/server.py"
    assert cfg["cwd"] == a and seen["cwd"] == os.path.realpath(a)


def test_serve_bench_resolves_the_strata_control_once(tmp_path, monkeypatch):
    """`serve bench` likewise resolves the Control once when starting the engine. Name the Break: bench computes dirs
    separately (as it did before the fix) -> interpreter from one version, workdir / run config from another -> red."""
    from local_llm.serve import bench as B  # noqa: PLC0415
    dep, a, _b = _strata_host_with_two_controls(tmp_path, monkeypatch)
    seen = {}

    class Started(Exception):
        pass

    def fake_popen(argv, **kw):
        seen.update(argv=list(argv), cwd=kw.get("cwd"))
        raise Started()
    monkeypatch.setattr(B, "port_busy", lambda host, port: False)
    monkeypatch.setattr(B.P, "mem_snapshot", lambda: {})
    monkeypatch.setattr(B.subprocess, "Popen", fake_popen)
    with pytest.raises(Started):
        B.run(dep, "strata-metal", [], log_dir=str(tmp_path))
    cfg = json.loads((tmp_path / "strata" / "install" / "local-llm-inkling-2-mini-sq20.json").read_text())
    assert seen["argv"][:2] == [a + "/python/bin/python3", a + "/serve/server.py"]
    assert seen["cwd"] == a and cfg["cwd"] == a


def test_blocked_paths_reports_a_file_whose_open_hangs(tmp_path):
    """macOS TCC: a pm2-started process reading an external volume for the first time blocks in open() until someone clicks
    "Allow" (hit on friday 2026-11-29: the engine app showed online but never answered).
    Name the Break: no time-limited trial read before starting the engine -> `serve engine` just hangs silently / files
    that fail to open (with an error) also counted as blocked -> red."""
    import threading
    ok, hang, gone = tmp_path / "ok.bin", tmp_path / "hang.bin", tmp_path / "gone.bin"
    ok.write_bytes(b"x")
    hang.write_bytes(b"x")
    release = threading.Event()

    def opener(path, mode):
        if str(path) == str(hang):
            release.wait(5)
        return open(path, mode)
    try:
        got = cli.blocked_paths([str(ok), str(hang), str(gone), str(tmp_path)], timeout_s=0.3, opener=opener)
    finally:
        release.set()
    assert got == [str(hang)]
