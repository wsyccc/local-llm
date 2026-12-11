# -*- coding: utf-8 -*-
"""pf allowlist (`serve/pf.py`): rules admit only the allowlist, re-judged by the real pfctl parser, the LaunchDaemon plist,
install.sh (all system programs swapped for stubs in tmp, ⛔ no real pfctl / launchctl / sudo is touched), the post-install
self-check verdict, and probe classification.

The deploy config comes from `helpers.make_deploy`, with friday's addresses / ports hand-written (these are the acceptance
criteria, ⛔ never derived from deploy/friday/serve.json).
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import socketserver
import stat
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import make_deploy  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import health as H  # noqa: E402
from local_llm.serve import pf as PF  # noqa: E402

FRIDAY_PEERS = {"server": "10.0.0.6", "rusty": "10.0.0.8", "friday": "10.0.0.9", "loopback": "127.0.0.1"}


def _friday(tmp_path, **over):
    kw = dict(machine="friday", lan_addr="10.0.0.9", allowed_peers=FRIDAY_PEERS,
              proxy_port=18080, engine_port=18081, embed_port=18082)
    kw.update(over)
    return make_deploy(tmp_path, **kw)


# Rule semantics: one rule per line, all quick => the first match wins; no match = pf's default pass. Expected values are
# the hand-written acceptance criteria (server / rusty / friday itself pass, proxy->engine loopback passes, the mac is blocked).
PF_CASES = [
    ("lo0", "127.0.0.1", 18081, "pass"),        # proxy -> engine (the first version blocked this and broke the whole service)
    ("lo0", "10.0.0.9", 18080, "pass"),      # friday itself via its own LAN address (macOS uses lo0)
    ("lo0", "10.0.0.9", 18081, "pass"),
    ("en0", "10.0.0.6", 18080, "pass"),      # server
    ("en0", "10.0.0.8", 18080, "pass"),      # rusty
    ("en0", "10.0.0.160", 18080, "block"),   # MacBook
    ("en0", "10.0.0.5", 18080, "block"),     # nas
    ("en0", "10.0.0.6", 18081, "block"),     # the engine port is closed to the LAN, even for allowlisted sources
    ("en0", "10.0.0.160", 22, "default"),    # other ports are never touched
]
_PF_RULE = re.compile(r"^(pass|block)\b(?:\s+drop)?\s+in\s+quick(?:\s+on\s+(\S+))?.*?\sfrom\s+(\S+)\s+to\s+any"
                      r"\s+port\s+=\s+(\d+)")


def _expand_pf(text):
    """Expand render_rules text per pf syntax into one rule per line (`{ a, b }` cartesian product, `port N` -> `port = N`)."""
    out = []
    for raw in text.splitlines():
        rows = [raw.split("#", 1)[0].strip()]
        if not rows[0]:
            continue
        while any("{" in r for r in rows):
            nxt = []
            for r in rows:
                if "{" not in r:
                    nxt.append(r)
                    continue
                head, rest = r.split("{", 1)
                body, tail = rest.split("}", 1)
                nxt += [f"{head}{x.strip()}{tail}" for x in body.split(",") if x.strip()]
            rows = nxt
        out += [re.sub(r"\bport (\d+)", r"port = \1", r) for r in rows]
    return out


def _pf_verdict(lines, iface, src, dport):
    rules = [_PF_RULE.match(ln) for ln in lines]
    assert all(rules), [ln for ln, m in zip(lines, rules) if not m]        # an unrecognized line = the verdict could miss it, so fail loudly first
    for m in rules:
        action, on, frm, port = m.groups()
        if (on and on != iface) or (frm != "any" and frm != src) or int(port) != dport:
            continue
        return action
    return "default"


def test_pf_rules_pass_loopback_then_whitelist_then_drop_the_rest(tmp_path):
    text = PF.render_rules(_friday(tmp_path))
    got = {c[:3]: _pf_verdict(_expand_pf(text), *c[:3]) for c in PF_CASES}
    assert got == {c[:3]: c[3] for c in PF_CASES}
    rules = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert not any(ln.startswith("table") or "<" in ln for ln in rules), rules   # the pass line uses no table
    assert not any(ln.startswith("set ") for ln in rules)                       # `set skip` has no effect inside an anchor


def test_pf_rules_follow_the_deploys_ports(tmp_path):
    """Name the Break: ports hard-coded to 18080 / 18081 -> a deploy with other ports blocks the wrong ports -> red."""
    text = PF.render_rules(_friday(tmp_path, proxy_port=28080, engine_port=28081, embed_port=28082))
    lines = _expand_pf(text)
    assert _pf_verdict(lines, "en0", "10.0.0.6", 28080) == "pass"
    assert _pf_verdict(lines, "en0", "10.0.0.160", 28080) == "block"
    assert _pf_verdict(lines, "lo0", "127.0.0.1", 28081) == "pass"
    assert _pf_verdict(lines, "en0", "10.0.0.6", 18080) == "default"


@pytest.mark.skipif(not os.access("/sbin/pfctl", os.X_OK), reason="no pfctl (not macOS)")
def test_pf_rules_judged_on_the_real_pfctl_parser_and_o_none_keeps_long_lists_out_of_tables(tmp_path):
    def parsed(text):
        f = tmp_path / "r.pf"
        f.write_text(text, encoding="utf-8")
        r = subprocess.run(["/sbin/pfctl", "-nv", "-o", "none", "-a", "com.apple/999.test", "-f", str(f)],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        return [ln for ln in r.stdout.splitlines() if ln.strip()]
    lines = parsed(PF.render_rules(_friday(tmp_path)))
    assert {c[:3]: _pf_verdict(lines, *c[:3]) for c in PF_CASES} == {c[:3]: c[3] for c in PF_CASES}
    seven = dict(FRIDAY_PEERS, a="10.1.0.1", b="10.1.0.2", c="10.1.0.3")
    lines = parsed(PF.render_rules(_friday(tmp_path, allowed_peers=seven)))
    assert not any("<" in ln for ln in lines), lines             # the default optimizer rewrites >= 6 addresses into <__automatic_0>
    assert sum(" from 10.1.0." in ln for ln in lines) == 3


def test_pf_bundle_plist_is_valid_and_reapplies_with_the_optimizer_off(tmp_path):
    """Anchor / label names keep the installed set (renaming = a freshly rendered "uninstall" cannot find the installed copy).
    Expected values hand-written."""
    dep = _friday(tmp_path)
    files = PF.write_bundle(str(tmp_path / "pf"), dep)
    with open(files["plist"], "rb") as fh:
        pl = plistlib.load(fh)
    assert pl["Label"] == "io.example.qwen-pf" and pl["RunAtLoad"] is True and pl["StartInterval"] == 300
    assert pl["ProgramArguments"][2].startswith(
        "/sbin/pfctl -o none -a com.apple/260.example-qwen -f /etc/pf.anchors/example-qwen")
    cmds = PF.owner_commands(files, dep)
    assert f"sudo /bin/sh {files['install']}\n" in cmds and "run on friday" in cmds
    assert "--config " + os.path.join(str(tmp_path), "serve.json") + " --phase after" in cmds
    assert "http://10.0.0.9:18080/healthz" in cmds
    assert stat.S_IMODE(os.stat(tmp_path / "pf").st_mode) == 0o700           # install.sh runs as root: the directory is ours only
    written = _expand_pf(open(files["rules"], encoding="utf-8").read())            # the installed rules still meet the acceptance criteria
    assert {c[:3]: _pf_verdict(written, *c[:3]) for c in PF_CASES} == {c[:3]: c[3] for c in PF_CASES}


def test_pf_bundle_refuses_a_directory_owned_by_someone_else(tmp_path, monkeypatch):
    monkeypatch.setattr(PF.os, "getuid", lambda: os.stat(tmp_path).st_uid + 1)
    with pytest.raises(PermissionError):
        PF.write_bundle(str(tmp_path / "pf"), _friday(tmp_path))


# ── install.sh: really run the rendered script, with every system program swapped for a stub in tmp ──
_FAKE_PFCTL = """echo "pfctl $*" >> "$FAKE_LOG"
case "$*" in
  "-s info") if [ -f "$FAKE_ST/enabled" ]; then echo "Status: Enabled"; else echo "Status: Disabled"; fi ;;
  "-E") : > "$FAKE_ST/enabled"; echo "No ALTQ support in kernel"; echo "pf enabled"; echo "Token : 4242" ;;
  "-X 4242") rm -f "$FAKE_ST/enabled" ;;
  *" -f "*) if [ -f "$FAKE_ST/fail_load" ]; then echo "syntax error" >&2; exit 1; fi ;;
esac
exit 0
"""
_FAKE_LAUNCHCTL = """echo "launchctl $*" >> "$FAKE_LOG"
case "$1" in
  bootstrap) n=$(cat "$FAKE_ST/bootstrap_fails" 2>/dev/null || echo 0)
             if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$FAKE_ST/bootstrap_fails"; exit 5; fi ;;
esac
exit 0
"""
#: Self-check stub: install.sh calls `"$PY" "$CLI" serve pf selfcheck --config "$CFG" --phase <phase>` (PY=/bin/sh, CLI=this stub).
#: Records the full argument list; phase is the last argument.
_FAKE_CHECK = """for a in "$@"; do phase="$a"; done
echo "check $phase" >> "$FAKE_LOG"
echo "args $*" >> "$FAKE_LOG.args"
if [ -f "$FAKE_ST/kill_$phase" ]; then kill -TERM "$PPID"; fi
if [ -f "$FAKE_ST/fail_$phase" ]; then exit 1; fi
exit 0
"""


def _run_install(tmp_path, *, uid=0, flags=(), script="install"):
    fake, st = tmp_path / "fake", tmp_path / "st"
    fake.mkdir(exist_ok=True)
    st.mkdir(exist_ok=True)
    for f in flags:
        (st / f).write_text("")

    def stub(name, body):
        p = fake / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(0o755)
        return str(p)
    tools = {t: stub(t, f'echo "{t} $*" >> "$FAKE_LOG"\nexit 0\n') for t in ("install", "rm", "chown", "sleep")}
    tools["launchctl"] = stub("launchctl", _FAKE_LAUNCHCTL)
    tools.update(pfctl=stub("pfctl", _FAKE_PFCTL), id=stub("id", f"echo {uid}\n"),
                 sudo=stub("sudo", 'shift 3\nexec "$@"\n'),                 # drop `-u <user> -H`, run the rest as is
                 sed=shutil.which("sed"), grep=shutil.which("grep"), date=shutil.which("date"))
    dep = _friday(tmp_path)
    files = PF.write_bundle(str(tmp_path / "bundle"), dep, python="/bin/sh", cli=stub("check", _FAKE_CHECK),
                            run_as="owner", tools=tools)
    log = tmp_path / "calls.log"
    env = dict(os.environ, FAKE_LOG=str(log), FAKE_ST=str(st))
    r = subprocess.run(["/bin/sh", files[script]], capture_output=True, text=True, env=env, timeout=60)
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return r, calls, files


ANCHOR_LOAD = "pfctl -o none -a com.apple/260.example-qwen -f /etc/pf.anchors/example-qwen"
REVERT = ["launchctl bootout system/io.example.qwen-pf",
          "rm -f /Library/LaunchDaemons/io.example.qwen-pf.plist /etc/pf.anchors/example-qwen",
          "pfctl -a com.apple/260.example-qwen -F all"]
BOOTSTRAP = "launchctl bootstrap system /Library/LaunchDaemons/io.example.qwen-pf.plist"


def _after(calls, marker):
    return calls[calls.index(marker) + 1:]


def test_pf_install_without_root_touches_nothing(tmp_path):
    r, calls, _ = _run_install(tmp_path, uid=501)
    assert r.returncode == 2 and calls == []


def test_pf_install_does_not_install_when_the_baseline_already_fails(tmp_path):
    r, calls, _ = _run_install(tmp_path, flags=("fail_before",))
    assert r.returncode == 3 and calls == ["check before"]


def test_pf_install_happy_path_checks_before_and_after_and_never_reverts(tmp_path):
    r, calls, _ = _run_install(tmp_path)
    assert r.returncode == 0, r.stderr
    assert calls[0] == "check before" and calls[-1] == "check after"
    assert calls.index(ANCHOR_LOAD) < calls.index("pfctl -E") < calls.index(BOOTSTRAP) < calls.index("check after")
    assert REVERT[1] not in calls and REVERT[2] not in calls and "pfctl -X 4242" not in calls   # bootout removes the old copy before install; it is not a rollback


def test_pf_install_runs_the_selfcheck_through_this_repos_cli_with_the_deploy_config(tmp_path):
    """Name the Break: the self-check runs without `--config` (the CLI cannot read the deploy config -> every check fails ->
    always rolls back) -> red."""
    r, _calls, files = _run_install(tmp_path)
    assert r.returncode == 0, r.stderr
    args = (tmp_path / "calls.log.args").read_text(encoding="utf-8").splitlines()
    cfg = os.path.join(str(tmp_path), "serve.json")
    assert args == ["args serve pf selfcheck --config %s --phase before" % cfg,
                    "args serve pf selfcheck --config %s --phase after" % cfg]


def test_pf_install_failed_after_check_leaves_evidence_reverts_releases_pf_and_rechecks(tmp_path):
    r, calls, files = _run_install(tmp_path, flags=("fail_after",))
    assert r.returncode == 1
    tail = _after(calls, "check after")
    for c in REVERT + ["pfctl -X 4242"]:
        assert c in tail, (c, tail)
    assert tail[-1] == "check restored"
    assert "post-install self-check failed" in open(files["diag"], encoding="utf-8").read()
    assert "pfctl -a com.apple/260.example-qwen -vv -s rules" in tail      # evidence before rollback: counters still there
    assert tail.index("pfctl -a com.apple/260.example-qwen -vv -s rules") < tail.index(REVERT[2])


def test_pf_install_does_not_release_a_pf_it_did_not_enable(tmp_path):
    r, calls, _ = _run_install(tmp_path, flags=("fail_after", "enabled"))
    assert r.returncode == 1 and "pfctl -E" not in calls and not any(c.startswith("pfctl -X") for c in calls)
    assert REVERT[2] in calls


def test_pf_install_rules_that_do_not_load_revert_before_the_daemon_starts(tmp_path):
    r, calls, _ = _run_install(tmp_path, flags=("fail_load",))
    assert r.returncode == 1
    assert not any(c.startswith("launchctl bootstrap") for c in calls) and "check after" not in calls
    assert REVERT[2] in calls and calls[-1] == "check restored"


def test_pf_install_retries_a_daemon_bootstrap_that_races_launchds_teardown_but_gives_up_bounded(tmp_path):
    (tmp_path / "st").mkdir()
    (tmp_path / "st" / "bootstrap_fails").write_text("2")
    r, calls, _ = _run_install(tmp_path)
    assert r.returncode == 0, r.stderr
    assert calls.count(BOOTSTRAP) == 3
    (tmp_path / "st" / "bootstrap_fails").write_text("99")
    (tmp_path / "calls.log").unlink()
    r, calls, _ = _run_install(tmp_path)
    assert r.returncode == 1 and REVERT[2] in calls and "check after" not in calls
    assert calls.count(BOOTSTRAP) == 5


def test_pf_install_interrupted_during_the_after_check_still_reverts(tmp_path):
    r, calls, _ = _run_install(tmp_path, flags=("kill_after",))
    assert r.returncode == 1
    tail = _after(calls, "check after")
    assert REVERT[2] in tail and "pfctl -X 4242" in tail and tail[-1] == "check restored"


def test_pf_uninstall_removes_only_what_install_put_there(tmp_path):
    r, calls, _ = _run_install(tmp_path, script="uninstall")
    assert r.returncode == 0 and calls == REVERT


# ── self-check verdict ──
def _res(name, expect, outcome, via="ssh"):
    return PF.Result(PF.Probe(name, via, name, expect), outcome)


def _open_ok():
    return [_res("local", "open", "http-200", via="local-http"), _res("engine", "open", "connected", via="local-tcp"),
            _res("server", "open", "http-200"), _res("rusty", "open", "http-200")]


def test_judge_after_needs_every_open_path_and_a_dropped_outsider():
    assert PF.judge("after", _open_ok() + [_res("nas", "blocked", "dropped")])[0] == 0
    rc, lines = PF.judge("after", _open_ok() + [_res("nas", "blocked", "http-403")])
    assert rc == 1 and any("pf is not blocking" in ln for ln in lines)
    rc, lines = PF.judge("after", _open_ok()[:2] + [_res("server", "open", "http-503"), _res("rusty", "open", "http-200"),
                                                   _res("nas", "blocked", "dropped")])
    assert rc == 1 and any("could not reach the engine" in ln for ln in lines)
    assert PF.judge("after", _open_ok()[:1] + [_res("engine", "open", "dropped", via="local-tcp")] + _open_ok()[2:]
                    + [_res("nas", "blocked", "dropped")])[0] == 1


def test_judge_after_with_an_unprobeable_outsider_passes_but_says_go_check_elsewhere():
    rc, lines = PF.judge("after", _open_ok() + [_res("nas", "blocked", "unprobed")],
                         health_url="http://10.0.0.9:18080/healthz")
    assert rc == 0 and any("should be 000" in ln and "http://10.0.0.9:18080/healthz" in ln for ln in lines)
    rc, lines = PF.judge("after", _open_ok() + [_res("nas", "blocked", "dropped")])
    assert not any("should be 000" in ln for ln in lines)


def test_judge_before_and_restored_only_gate_on_the_open_paths():
    assert PF.judge("before", _open_ok() + [_res("nas", "blocked", "http-403")])[0] == 0
    assert PF.judge("restored", _open_ok() + [_res("nas", "blocked", "http-403")])[0] == 0
    assert PF.judge("before", _open_ok()[:2] + [_res("server", "open", "unprobed"), _res("rusty", "open", "http-200")])[0] == 1
    rc, lines = PF.judge("before", _open_ok() + [_res("nas", "blocked", "dropped")])
    assert rc == 0 and any("already unreachable before install" in ln for ln in lines)
    with pytest.raises(ValueError):
        PF.judge("during", _open_ok())


def test_parse_curl_tells_dropped_from_refused_from_hung():
    assert PF.parse_curl("200 0.001234", 0) == "http-200"
    assert PF.parse_curl("403 0.000762", 0) == "http-403"
    assert PF.parse_curl("000 0.000000", 28) == "dropped"
    assert PF.parse_curl("000 0.000000", 7) == "refused"
    assert PF.parse_curl("000 0.002100", 28) == "hung"
    assert PF.parse_curl("", 255) == "unprobed"
    assert PF.parse_curl("curl: not found", 127) == "unprobed"
    assert PF.parse_curl("000 0.000000", 6) == "error"


def test_probes_derive_open_and_blocked_from_the_whitelist(tmp_path):
    """The remote probes = deploy config `pf_probes`; address on the allowlist -> must pass, otherwise -> must be blocked.
    Name the Break: everything treated as "open" regardless of the allowlist / the remote curl target is not the proxy's
    /healthz -> red."""
    dep = _friday(tmp_path, pf_probes=[{"ssh": "server-remote", "addr": "10.0.0.6"},
                                       {"ssh": "rusty", "addr": "10.0.0.8"}, {"ssh": "nas", "addr": "10.0.0.5"}])
    ps = PF.probes(dep)
    assert [(p.via, p.target, p.expect) for p in ps] == [
        ("local-http", "http://10.0.0.9:18080/healthz", "open"),
        ("local-tcp", "127.0.0.1:18081", "open"),                       # proxy->engine loopback is its own probe
        ("ssh", "server-remote", "open"), ("ssh", "rusty", "open"), ("ssh", "nas", "blocked")]
    assert {p.url for p in ps if p.via == "ssh"} == {"http://10.0.0.9:18080/healthz"}
    assert [p.via for p in PF.probes(_friday(tmp_path))] == ["local-http", "local-tcp"]


def test_probe_timeout_outlasts_the_proxys_own_engine_timeout():
    """<= the proxy's engine-check timeout = with the engine path broken, the probe times out first and prints 000 (the
    source of the 2026-10-21 misreading). Same derivation as the health check."""
    assert PF.PROBE_TIMEOUT_S > C.ENGINE_HEALTH_TIMEOUT_S
    assert PF.PROBE_TIMEOUT_S == int(H.probe_timeout_s())


def test_local_http_probe_tells_hung_from_refused(monkeypatch):
    monkeypatch.setattr(PF, "PROBE_TIMEOUT_S", 0.3)
    hold = threading.Event()

    class Silent(socketserver.BaseRequestHandler):
        def handle(self):
            hold.wait(5)
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Silent)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        port = srv.server_address[1]
        r = PF._probe_local_http(PF.Probe("x", "local-http", f"http://127.0.0.1:{port}/healthz", "open"))
        assert r.outcome == "hung"
        r = PF._probe_local_tcp(PF.Probe("x", "local-tcp", f"127.0.0.1:{port}", "open"))
        assert r.outcome == "connected"
    finally:
        hold.set()
        srv.shutdown()
        srv.server_close()
    r = PF._probe_local_http(PF.Probe("x", "local-http", f"http://127.0.0.1:{port}/healthz", "open"))
    assert r.outcome == "refused"
    r = PF._probe_local_tcp(PF.Probe("x", "local-tcp", f"127.0.0.1:{port}", "open"))
    assert r.outcome == "refused"
