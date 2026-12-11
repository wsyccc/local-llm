# -*- coding: utf-8 -*-
"""local_llm.serve.pf -- kernel-level "the proxy port only admits the hosts in the deploy config's `allowed_peers`" (pf; macOS host).

Why pf: the macOS application firewall allows by **program**, not by source IP; an IP allowlist is only possible with pf.
It needs sudo => this module only **renders** files, and the owner runs the rendered `install.sh` with `sudo` on friday
(⛔ the harness never escalates itself; the self-check runs as the owner, ⛔ the harness's Python never runs as root).

## Installation (and why it is done this way)
- Rules go into a child anchor under `com.apple/` (`ANCHOR`): the stock `/etc/pf.conf` already has `anchor "com.apple/*"`,
  which evaluates all its child anchors => **no edit to `/etc/pf.conf`** (OS upgrades would overwrite it).
- pf is off by default (the `/etc/pf.conf` header says: "each component which utilizes PF is responsible for enabling ... via -E").
  The LaunchDaemon `LABEL` runs once at boot and then every `REAPPLY_S` seconds: reload the anchor rules + `-E` if pf is off --
  boot ordering / the OS turning pf off / rules being flushed all heal on the next tick (self-healing, no owner involvement).
- The proxy itself also rejects by the same allowlist (deploy config `allowed_peers`): before pf is installed, or in the
  minutes when pf is off, only allowlisted hosts still get through.
- **The owner pastes one command** (`install.sh`): pre-install baseline -> install -> post-install self-check -> on failure
  **capture evidence + roll back automatically + re-verify after rollback**.
  Self-check = `local-llm serve pf selfcheck --config <deploy config> --phase before|after|restored`; verdict = this module's `judge`;
  which paths are probed = `probes()` (the remote ones = deploy config `pf_probes`).
- ⚠ The anchor / LaunchDaemon names (`ANCHOR` / `LABEL` / the two system install paths) keep the set that is already installed
  (installed on friday 2026-10-21): renaming = a freshly rendered "uninstall" cannot find the installed copy, and the old rules
  stay in the system forever. ⛔ Do not rename for cosmetics.

## 2026-10-21: the first real install took the whole service down -- why the rules look like this now
The first version had three lines: `table <qwen_allowed> const {...}` / `pass in quick ... from <qwen_allowed> to any port 18080` /
`block drop in quick ... to any port { 18080, 18081 }`. After installing, server / rusty / friday itself all timed out on 18080 (000),
and friday could not reach 127.0.0.1:18081 either; rolling back with the three "uninstall" lines restored service.
- **18081 being blocked is certain**: the block line did not exempt loopback. Proxy -> engine goes over 127.0.0.1:18081 and the SYN
  is dropped (no RST, so it can only time out). friday connecting to **its own LAN address** also goes over lo0
  (2026-10-21 friday `route -n get 10.0.0.9` -> `interface: lo0`).
- **"The pass line did not take effect for .6/.8/.9" was most likely a misreading**: the proxy's `/healthz` asks the engine first
  (`proxy.engine_health`, 5s timeout); with the engine path dropped the proxy hangs the full 5s before answering 503, and the probe's
  `curl -m 5` is also 5s => it times out first and prints 000 -- identical to "18080 is unreachable". The first version kept no
  evidence; the root-side rule hit counters vanished with the rollback, so it cannot be proven 100%.
- Fix (eliminate both suspects at once rather than bet on one):
  1. First line `pass in quick on lo0 ... port { proxy, engine } no state`: all local traffic (loopback + the host reaching its own
     LAN address) passes, with no state tracking on loopback (equivalent to skipping lo0 for these two ports only).
     ⛔ Do not use `set skip on lo0`: `set` is a global option of the main ruleset; written into an anchor file, `pfctl -n` does not
     complain (measured on friday 2026-10-21), so never rely on it taking effect.
  2. The pass line uses an **inline address list**, loaded with `-o none`: no table (activation of `table ... const` inside a
     `com.apple/` child anchor is the second suspect).
     ⚠ Inlining alone is not enough: pfctl's default optimizer **automatically** rewrites an inline list of >= 6 addresses into a
     `<__automatic_0>` table; `-o none` turns that off (both forms seen with `pfctl -nv` on friday 2026-10-21).
  3. The self-check's HTTP probe timeout `PROBE_TIMEOUT_S` > the proxy's engine-check timeout => a broken engine path shows up as
     503 / hung, no longer confused with 000.
  4. A failed self-check captures evidence first (`pfctl -vv -s rules`, hit counters per rule) and only then rolls back => next time
     it is directly visible which line did not match.
"""
from __future__ import annotations

import concurrent.futures
import getpass
import http.client
import os
import shlex
import socket
import subprocess
import sys
import urllib.parse
from typing import Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple


from local_llm._internal import atomicio
from local_llm.serve import config as C

ANCHOR = "com.apple/260.example-qwen"
RULES_INSTALL_PATH = "/etc/pf.anchors/example-qwen"
LABEL = "io.example.qwen-pf"
PLIST_INSTALL_PATH = f"/Library/LaunchDaemons/{LABEL}.plist"
REAPPLY_S = 300
RULES_FILE = "example-qwen.pf"
PLIST_FILE = f"{LABEL}.plist"
INSTALL_FILE = "install.sh"
UNINSTALL_FILE = "uninstall.sh"
DIAG_FILE = "diag.txt"
#: This repo's CLI (install.sh calls its `serve pf selfcheck` as the owner).
LOCAL_LLM_CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                             "bin", "local-llm")

#: System programs used by the root-run scripts -- always absolute paths (root scripts do not trust PATH). Tests swap them for stubs in tmp.
SYS_TOOLS: Mapping[str, str] = {
    "pfctl": "/sbin/pfctl", "launchctl": "/bin/launchctl", "install": "/usr/bin/install", "rm": "/bin/rm",
    "id": "/usr/bin/id", "sudo": "/usr/bin/sudo", "chown": "/usr/sbin/chown", "sed": "/usr/bin/sed",
    "grep": "/usr/bin/grep", "date": "/bin/date", "sleep": "/bin/sleep",
}
#: On reinstall, `bootstrap` right after `launchctl bootout` can hit launchd still tearing down the old service (I/O error)
#: => bounded retries, 1 second apart.
BOOTSTRAP_TRIES = 5


def render_rules(deploy) -> str:
    allowed = ", ".join(deploy.allowed())
    ports = f"{{ {deploy.proxy_port}, {deploy.engine_port} }}"
    return (
        "# local_llm proxy allowlist -- rendered by local_llm/serve/pf.py, ⛔ do not edit by hand (change allowed_peers in the deploy config and re-render)\n"
        f"# 1) pass all local traffic: proxy->engine goes over 127.0.0.1:{deploy.engine_port}; the host reaching its own LAN address also uses lo0 (no state: no state tracking on loopback)\n"
        f"pass in quick on lo0 proto tcp from any to any port {ports} no state\n"
        f"# 2) proxy port {deploy.proxy_port} only admits these sources (inline list + loaded with -o none: no table)\n"
        f"pass in quick proto tcp from {{ {allowed} }} to any port {deploy.proxy_port}\n"
        "# 3) drop every other source connecting to these two ports\n"
        f"block drop in quick proto tcp from any to any port {ports}\n")


def apply_script(tools: Mapping[str, str] = SYS_TOOLS) -> str:
    """The one-liner the LaunchDaemon runs every tick (idempotent: reload the anchor rules; -E only if pf is off)."""
    return (f"{tools['pfctl']} -o none -a {ANCHOR} -f {RULES_INSTALL_PATH} 2>/dev/null; "
            f"{tools['pfctl']} -s info 2>/dev/null | {tools['grep']} -q 'Status: Enabled' || {tools['pfctl']} -E")


def render_plist() -> str:
    script = apply_script().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>{script}</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>{REAPPLY_S}</integer>
</dict>
</plist>
"""


def _shell_vars(tools: Mapping[str, str]) -> str:
    q = shlex.quote
    return "\n".join([
        f"PFCTL={q(tools['pfctl'])}; LAUNCHCTL={q(tools['launchctl'])}; INSTALL={q(tools['install'])}; "
        f"RM={q(tools['rm'])}; ID={q(tools['id'])}",
        f"SUDO={q(tools['sudo'])}; CHOWN={q(tools['chown'])}; SED={q(tools['sed'])}; GREP={q(tools['grep'])}; "
        f"DATE={q(tools['date'])}; SLEEP={q(tools['sleep'])}",
        f"ANCHOR={q(ANCHOR)}; LABEL={q(LABEL)}; RULES_DST={q(RULES_INSTALL_PATH)}; PLIST_DST={q(PLIST_INSTALL_PATH)}",
    ])


def render_install(*, bundle: str, python: str, cli: str, config: str, run_as: str,
                   tools: Mapping[str, str] = SYS_TOOLS) -> str:
    """The single `sudo /bin/sh install.sh` the owner pastes: baseline -> install -> self-check -> on failure capture
    evidence + roll back + re-verify.

    ⛔ No verdict logic here: all three self-checks are `local-llm serve pf selfcheck` (`judge`); this script only sequences
    and rolls back (thin orchestration). Rollback only touches what this module installed (LaunchDaemon / rules file / this
    anchor); if this script enabled pf, it releases only that one reference (`-X <token>`).
    """
    q = shlex.quote
    install = os.path.join(bundle, INSTALL_FILE)
    uninstall = os.path.join(bundle, UNINSTALL_FILE)
    lines = [
        "#!/bin/sh",
        "# local_llm · pf allowlist \"install + self-check + auto-rollback on failure\" -- rendered by local_llm/serve/pf.py, ⛔ do not edit by hand",
        f"# usage (on the host, as owner): sudo /bin/sh {install}",
        "# rc: 0 installed and self-check passed · 1 installed but failed -> evidence captured and rolled back · 2 not run with sudo · 3 baseline failed -> pf untouched",
        "set -u",
        _shell_vars(tools),
        f"RULES_SRC={q(os.path.join(bundle, RULES_FILE))}; PLIST_SRC={q(os.path.join(bundle, PLIST_FILE))}; "
        f"DIAG={q(os.path.join(bundle, DIAG_FILE))}",
        f"RUN_AS={q(run_as)}; PY={q(python)}; CLI={q(cli)}; CFG={q(config)}",
        "TOKEN=''",
        "ARMED=0",
        "",
        'check() { "$SUDO" -u "$RUN_AS" -H "$PY" "$CLI" serve pf selfcheck --config "$CFG" --phase "$1"; }',
        "pf_on() { \"$PFCTL\" -s info 2>/dev/null | \"$GREP\" -q 'Status: Enabled'; }",
        "revert() {",
        "  echo '── rolling back the pf allowlist ──'",
        '  "$LAUNCHCTL" bootout "system/$LABEL" 2>/dev/null',
        '  "$RM" -f "$PLIST_DST" "$RULES_DST"',
        '  "$PFCTL" -a "$ANCHOR" -F all 2>/dev/null',
        '  if [ -n "$TOKEN" ]; then "$PFCTL" -X "$TOKEN" 2>/dev/null; fi',
        "  ARMED=0",
        "}",
        "diag() {",
        '  { echo "# $1"; "$DATE"',
        "    echo '## pfctl -s info'; \"$PFCTL\" -s info",
        '    echo "## pfctl -a $ANCHOR -vv -s rules (hit counters per rule)"; "$PFCTL" -a "$ANCHOR" -vv -s rules',
        "    echo '## pfctl -s References'; \"$PFCTL\" -s References",
        "    echo '## pfctl -vv -s rules (main ruleset)'; \"$PFCTL\" -vv -s rules; } > \"$DIAG\" 2>&1",
        '  "$CHOWN" "$RUN_AS" "$DIAG" 2>/dev/null',
        "}",
        "fail() {",
        "  trap '' INT TERM HUP",
        '  echo "✗ $1 -> capturing evidence, then rolling back automatically" >&2',
        '  diag "$1"',
        "  revert",
        "  echo '── re-verifying after rollback ──'",
        '  if check restored; then echo "Service restored (rollback took effect). Evidence: $DIAG"',
        '  else echo "⚠ Service still unreachable after rollback -- not caused by these pf rules (or rollback incomplete). Evidence: $DIAG" >&2; fi',
        "  exit 1",
        "}",
        "on_signal() { if [ \"$ARMED\" = 1 ]; then fail 'interrupted mid-install'; fi; exit 1; }",
        "",
        'if [ "$("$ID" -u)" != 0 ]; then echo "must run with sudo: sudo /bin/sh $0" >&2; exit 2; fi',
        "",
        "echo \"── 1/3 pre-install baseline (probing as $RUN_AS; no install if it fails) ──\"",
        "if ! check before; then echo 'Pre-install baseline failed -> pf untouched. Get the service itself working first.' >&2; exit 3; fi",
        "",
        "trap on_signal INT TERM HUP",
        "ARMED=1",
        "echo '── 2/3 install ──'",
        "\"$INSTALL\" -o root -g wheel -m 644 \"$RULES_SRC\" \"$RULES_DST\" || fail 'cannot install the rules file'",
        "\"$INSTALL\" -o root -g wheel -m 644 \"$PLIST_SRC\" \"$PLIST_DST\" || fail 'cannot install the LaunchDaemon'",
        "\"$PFCTL\" -o none -a \"$ANCHOR\" -f \"$RULES_DST\" || fail 'pf will not load the rules'",
        "if ! pf_on; then TOKEN=$(\"$PFCTL\" -E 2>&1 | \"$SED\" -n 's/^Token : *//p'); fi",
        "pf_on || fail 'cannot enable pf'",
        '"$LAUNCHCTL" bootout "system/$LABEL" 2>/dev/null',
        "n=0",
        "until \"$LAUNCHCTL\" bootstrap system \"$PLIST_DST\"; do",
        f"  n=$((n + 1)); [ \"$n\" -ge {BOOTSTRAP_TRIES} ] && fail 'LaunchDaemon will not start'; \"$SLEEP\" 1",
        "done",
        '"$PFCTL" -a "$ANCHOR" -s rules',
        "",
        "echo '── 3/3 post-install self-check ──'",
        "check after || fail 'post-install self-check failed'",
        "trap - INT TERM HUP",
        "ARMED=0",
        f"echo {q('✓ pf allowlist installed and self-check passed. To remove: sudo /bin/sh ' + uninstall)}",
        "exit 0",
        "",
    ]
    return "\n".join(lines)


def render_uninstall(tools: Mapping[str, str] = SYS_TOOLS) -> str:
    return "\n".join([
        "#!/bin/sh",
        "# local_llm · remove the pf allowlist -- rendered by local_llm/serve/pf.py, ⛔ do not edit by hand",
        "set -u",
        _shell_vars(tools),
        'if [ "$("$ID" -u)" != 0 ]; then echo "must run with sudo: sudo /bin/sh $0" >&2; exit 2; fi',
        '"$LAUNCHCTL" bootout "system/$LABEL" 2>/dev/null',
        '"$RM" -f "$PLIST_DST" "$RULES_DST"',
        '"$PFCTL" -a "$ANCHOR" -F all 2>/dev/null',
        "echo 'Removed: LaunchDaemon unloaded, rules file deleted, this anchor flushed (pf itself stays enabled -- with no other rules it blocks nothing)'",
        "",
    ])


def write_bundle(out_dir: str, deploy, *, python: str = "", cli: str = LOCAL_LLM_CLI, run_as: str = "",
                 tools: Mapping[str, str] = SYS_TOOLS) -> Dict[str, str]:
    """Render the full set (rules / LaunchDaemon / install / uninstall). The directory must be ours and is tightened to
    700 -- the install.sh inside runs as root."""
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    if os.stat(out_dir).st_uid != os.getuid():
        raise PermissionError(f"{out_dir} is not owned by this user -- the install.sh inside runs as root; use another directory")
    os.chmod(out_dir, 0o700)
    files = {k: os.path.join(out_dir, n) for k, n in (("rules", RULES_FILE), ("plist", PLIST_FILE),
                                                      ("install", INSTALL_FILE), ("uninstall", UNINSTALL_FILE),
                                                      ("diag", DIAG_FILE))}
    atomicio.write_text_atomic(files["rules"], render_rules(deploy), mode=0o644)
    atomicio.write_text_atomic(files["plist"], render_plist(), mode=0o644)
    atomicio.write_text_atomic(files["install"], render_install(
        bundle=out_dir, python=python or sys.executable, cli=cli, config=deploy.path,
        run_as=run_as or getpass.getuser(), tools=tools), mode=0o644)
    atomicio.write_text_atomic(files["uninstall"], render_uninstall(tools), mode=0o644)
    return files


def owner_commands(files: Mapping[str, str], deploy) -> str:
    """Commands the owner pastes on the host (install / remove / verify)."""
    return "\n".join([
        "# ── run on %s (owner; needs sudo) ──" % deploy.machine,
        "# install (one command: baseline -> install -> self-check -> on failure capture evidence + auto-rollback + re-verify):",
        f"sudo /bin/sh {files['install']}",
        "# remove:",
        f"sudo /bin/sh {files['uninstall']}",
        f"#   (if the render directory is gone, use these three) sudo launchctl bootout system/{LABEL}; "
        f"sudo rm {PLIST_INSTALL_PATH} {RULES_INSTALL_PATH}; sudo pfctl -a {ANCHOR} -F all",
        "# ── verify ──",
        "# is it working now (no sudo, run any time; on %s): cd %s && bin/local-llm serve pf selfcheck --config %s --phase after"
        % (deploy.machine, deploy.repo_dir, deploy.path),
        f"# from a host NOT on the allowlist (403 before install, 000 after): "
        f"curl -s -m 20 -o /dev/null -w '%{{http_code}}\\n' {deploy.health_url()}",
    ])


# ═══════════ post-install self-check (`local-llm serve pf selfcheck`) ═══════════
#: Total HTTP probe timeout (seconds). ⛔ Must be > the proxy's engine-check timeout (`config.ENGINE_HEALTH_TIMEOUT_S`): with
#: the engine path broken, the proxy hangs that long before answering 503; a probe timeout <= that times out first and prints
#: 000 -- exactly how "loopback blocked" was misread as "the pass line did not take effect" on 2026-10-21.
#: Same derivation as `health.probe_timeout_s()` (x 3).
PROBE_TIMEOUT_S = int(3 * C.ENGINE_HEALTH_TIMEOUT_S)
#: TCP connect timeout (seconds). A connection dropped by pf gets no RST and can only wait this long => "blocked" is judged by it.
CONNECT_TIMEOUT_S = 5
#: ssh's own connect timeout (seconds).
SSH_CONNECT_TIMEOUT_S = 8
PHASES = ("before", "after", "restored")
EXPECT_OPEN, EXPECT_BLOCKED = "open", "blocked"

#: Possible probe outcome shapes (`outcome`). An HTTP answer = `http-<code>`.
DROPPED = "dropped"        # connect timeout = packets dropped (pf blocks this source)
REFUSED = "refused"        # nobody listening on the port (got RST)
HUNG = "hung"              # connected, but no HTTP answer within PROBE_TIMEOUT_S
CONNECTED = "connected"    # plain TCP probe connected
UNPROBED = "unprobed"      # could not probe (ssh failed / output unrecognized) => no verdict
ERROR = "error"


class Probe(NamedTuple):
    name: str
    via: str        # "local-http" | "local-tcp" | "ssh"
    target: str     # URL / "host:port" / ssh alias
    expect: str     # EXPECT_OPEN | EXPECT_BLOCKED
    url: str = ""   # ssh probes: which address to curl on the remote side (the proxy's /healthz)


class Result(NamedTuple):
    probe: Probe
    outcome: str
    detail: str = ""


def probes(deploy) -> List[Probe]:
    """Paths the self-check probes: two on the host itself + every host in the deploy config's `pf_probes` (ssh alias + address):
    address on the allowlist -> must pass; not on it -> must be blocked (a host that is off the allowlist but reachable by
    ssh from the host stands in for "everyone else")."""
    allowed = deploy.allowed()
    out = [Probe("host -> proxy -> engine (via LAN address, over lo0)", "local-http", deploy.health_url(), EXPECT_OPEN),
           Probe("host -> engine loopback", "local-tcp", f"{C.ENGINE_HOST}:{deploy.engine_port}", EXPECT_OPEN)]
    for alias, addr in deploy.pf_probes:
        out.append(Probe(f"{alias} ({addr}) -> proxy", "ssh", alias, EXPECT_OPEN if addr in allowed else EXPECT_BLOCKED,
                         url=deploy.health_url()))
    return out


def parse_curl(stdout: str, rc: int) -> str:
    """Remote `curl -w '%{http_code} %{time_connect}'` output + ssh's rc (= the remote curl's rc; 255 = ssh itself failed) -> outcome."""
    if rc == 255:
        return UNPROBED
    parts = (stdout or "").split()
    try:
        code, tconn = int(parts[0]), float(parts[1])
    except (IndexError, ValueError):
        return UNPROBED
    if code > 0:
        return f"http-{code}"
    if tconn > 0:
        return HUNG
    return {28: DROPPED, 7: REFUSED}.get(rc, ERROR)


def ok_for(probe: Probe, outcome: str) -> bool:
    if probe.expect == EXPECT_BLOCKED:
        return outcome == DROPPED
    return outcome == (CONNECTED if probe.via == "local-tcp" else "http-200")


#: One-line explanation shown on failure (by outcome).
HINTS: Mapping[str, str] = {
    DROPPED: "connect timeout = packets dropped (pf blocks this source)",
    REFUSED: "nobody listening on the port (proxy / engine not running?)",
    HUNG: f"connected but no answer in {PROBE_TIMEOUT_S}s -- proxy waiting on the engine? see the \"engine loopback\" line",
    UNPROBED: "could not probe (ssh failed / output unrecognized) => no verdict",
    "http-503": "proxy answered 503 = the proxy could not reach the engine (loopback blocked / engine not running)",
    "http-403": "proxy rejected by allowlist (deploy config allowed_peers does not match this host)",
}


def _hint(p: Probe, outcome: str) -> str:
    if p.expect == EXPECT_BLOCKED and outcome.startswith("http-"):
        return "packets reached the proxy = pf is not blocking"
    return HINTS.get(outcome, "")


def judge(phase: str, results: Sequence[Result], *, health_url: str = "") -> Tuple[int, List[str]]:
    """-> `(rc, human-readable lines)`. rc 0 = this phase passed; 1 = failed (install.sh acts on it: no install before /
    roll back after / alert after rollback).

    - "Must pass" probes (EXPECT_OPEN) must all pass in every phase; "could not probe" counts as a failure (when unsure,
      never change anything / always roll back).
    - "Must be blocked" probes (EXPECT_BLOCKED) are judged only in `after`: getting an HTTP answer = pf is not blocking =>
      failure (installed but ineffective; roll back with evidence); could not probe => not judged, with a hint to verify from a
      host off the allowlist. In `before` / `restored` they are informational only (before install the proxy should answer 403).
    """
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {PHASES}")
    lines: List[str] = []
    bad = False
    blocked_judged = False
    for r in results:
        p = r.probe
        judged = p.expect == EXPECT_OPEN or phase == "after"
        good = ok_for(p, r.outcome)
        if p.expect == EXPECT_BLOCKED and phase == "after" and r.outcome == UNPROBED:
            judged = False
        if judged and not good:
            bad = True
        if p.expect == EXPECT_BLOCKED and judged:
            blocked_judged = True
        mark = ("✓" if good else "✗") if judged else "·"
        hint = "" if (good or not judged) else _hint(p, r.outcome)
        extra = "".join(f"; {x}" for x in (hint, r.detail) if x)
        lines.append(f"{mark} {p.name}: expected {p.expect}, got {r.outcome}{extra}")
    if phase == "after" and not blocked_judged:
        lines.append(f"⚠ \"off-allowlist hosts are blocked\" was not verified -- from a host off the allowlist run: curl -s -m 20 -o /dev/null "
                     f"-w '%{{http_code}}\\n' {health_url or '<proxy /healthz>'}   -> should be 000 (403 before install)")
    if phase == "before":
        for r in results:
            if r.probe.expect == EXPECT_BLOCKED and r.outcome == DROPPED:
                lines.append(f"⚠ {r.probe.name} is already unreachable before install -- this probe cannot show pf's effect afterwards")
    lines.append(f"{'✗ FAIL' if bad else '✓ PASS'} (phase={phase})")
    return (1 if bad else 0), lines


# ── thin IO: actually probe ──────────────────────────────────────────────
def _probe_local_http(p: Probe) -> Result:
    u = urllib.parse.urlsplit(p.target)
    conn = http.client.HTTPConnection(u.hostname or "", u.port or 80, timeout=CONNECT_TIMEOUT_S)
    try:
        try:
            conn.connect()
        except socket.timeout:
            return Result(p, DROPPED)
        except ConnectionRefusedError:
            return Result(p, REFUSED)
        conn.sock.settimeout(PROBE_TIMEOUT_S)
        try:
            conn.request("GET", u.path or "/")
            r = conn.getresponse()
            r.read(1 << 16)
            return Result(p, f"http-{r.status}")
        except socket.timeout:
            return Result(p, HUNG)
    except (OSError, http.client.HTTPException) as e:
        return Result(p, ERROR, f"{type(e).__name__}: {e}")
    finally:
        conn.close()


def _probe_local_tcp(p: Probe) -> Result:
    host, _, port = p.target.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=CONNECT_TIMEOUT_S).close()
        return Result(p, CONNECTED)
    except socket.timeout:
        return Result(p, DROPPED)
    except ConnectionRefusedError:
        return Result(p, REFUSED)
    except OSError as e:
        return Result(p, ERROR, f"{type(e).__name__}: {e}")


def _probe_ssh(p: Probe) -> Result:
    remote = (f"curl -s --connect-timeout {CONNECT_TIMEOUT_S} -m {PROBE_TIMEOUT_S} -o /dev/null "
              f"-w '%{{http_code}} %{{time_connect}}' {shlex.quote(p.url)}")
    argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT_S}", p.target, remote]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=SSH_CONNECT_TIMEOUT_S + PROBE_TIMEOUT_S + 15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Result(p, UNPROBED, f"{type(e).__name__}")
    out = parse_curl(r.stdout, r.returncode)
    return Result(p, out, "" if out != UNPROBED else (r.stderr.strip().splitlines() or [f"rc={r.returncode}"])[-1][:120])


_RUNNERS = {"local-http": _probe_local_http, "local-tcp": _probe_local_tcp, "ssh": _probe_ssh}


def run_probes(ps: Sequence[Probe]) -> List[Result]:
    """Probe concurrently (the worst probe waits out its full timeout; running them serially would leave the owner waiting
    over a minute). Order matches `ps`."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(ps))) as ex:
        return list(ex.map(lambda p: _RUNNERS[p.via](p), ps))
