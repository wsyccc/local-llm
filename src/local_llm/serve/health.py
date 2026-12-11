# -*- coding: utf-8 -*-
"""local_llm.serve.health -- host health check (`local-llm serve check`): verdict `judge` (pure function) + collection
`collect` + the callers' health probe `probe_proxy` + per-tick self-healing `tick`.

Seven checks (all driven by the deploy config; every fix says **on which host** and gives a paste-ready command):
- `serve[deploy]`     the deploy config loads and is self-consistent (`deploycfg.problems`: was the resident profile's peak
                      measured at the current window, is the host's address on the allowlist);
- `serve[keys]`       engine key and each caller's hash present (presence only, ⛔ never values); a first-handoff file not yet
                      picked up -> PENDING;
- `<app>[pm2]`        are engine / proxy running in pm2;
- `<engine>[argv]`    was the running engine process started from the **current** declaration (`engines.argv`): code deploys do
                      not restart the engine, so a changed declaration only takes effect after a manual restart -> PENDING;
                      both missing (`argv_drift`) and extra (`argv_extra`) args count;
- `<engine>[settings]` the settings passed via env and invisible on the command line (APC): ask the running engine
                      `GET /v1/settings` (`settings_drift`);
- `<engine>[config]`  do the files written before engine start (Strata's run config) match the current declaration
                      (`files_drift`; only for engines that write files);
- `<proxy>[healthz]`  does the proxy answer, and does the engine behind it answer.

**Alerting belongs to the operator**: this module only gives verdicts (`tick` -> `ok|failing|stopped|not-deployed` + a
plain-language reason + what was self-healed); the sustained-failure gate and DMs are the operator's job (on friday the dev
harness's health checker calls `local-llm serve check --tick --json` every tick; see `docs/design/operations.md`).
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from local_llm import engines as EN
from local_llm._internal import nodebin
from local_llm._internal.rows import DRIFT, MATCH, PENDING, UNJUDGEABLE, Row, render_oneline
from local_llm.serve import config as C
from local_llm.serve import deploycfg as D
from local_llm.serve import keys as K

MARKER = "[local-llm]"


def probe_timeout_s() -> float:
    """Timeout for probing the proxy's `/healthz` = the proxy's engine-check timeout x 3. With the engine unreachable the
    proxy hangs the full `config.ENGINE_HEALTH_TIMEOUT_S` before answering 503; if both were equal the prober would time out
    first and report "proxy answered, engine down" as "proxy unreachable" (exactly the pf misreading). ⛔ Never make it an
    independent number."""
    return 3 * float(C.ENGINE_HEALTH_TIMEOUT_S)


def probe_proxy(url: str, timeout: Optional[float] = None) -> dict:
    """GET the proxy's `/healthz` (no key) -> `{ok, http, body | error}`. This is the callers' health probe. Timeout
    defaults to `probe_timeout_s()`."""
    u = urlsplit(url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=probe_timeout_s() if timeout is None else timeout)
    try:
        conn.request("GET", u.path or "/healthz")
        r = conn.getresponse()
        raw = r.read(1 << 20)
        try:
            body = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            body = {"raw": raw[:200].decode("utf-8", "replace")}
        return {"ok": r.status == 200 and bool(body.get("ok")), "http": r.status, "body": body}
    except (OSError, http.client.HTTPException) as e:
        return {"ok": False, "http": None, "error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()


def render_probe(got: Mapping) -> str:
    if got.get("ok"):
        eng = (got.get("body") or {}).get("engine") or {}
        return f"OK proxy and engine both up (engine status={eng.get('status')} mode={eng.get('mode')})"
    if got.get("error"):
        return f"proxy unreachable: {got['error']}"
    eng = (got.get("body") or {}).get("engine") or {}
    return f"proxy up, engine unhealthy: http={got.get('http')} engine={json.dumps(eng, ensure_ascii=False)[:200]}"


def argv_drift(running: str, want: List[str]) -> List[str]:
    """Which parts of the declaration the running engine's command line (`ps -o command=`) lacks -> `["--max-num-seqs 1", ...]`
    (empty = consistent). Only compares `want[1:]` (`want[0]` is the entry point; at run time an interpreter precedes it);
    the `--api-key` value is ignored on both sides."""
    got = running.split()
    got = [("<key>" if i and got[i - 1] == "--api-key" else a) for i, a in enumerate(got)]
    missing: List[str] = []
    i = 1
    while i < len(want):
        a = want[i]
        nxt = want[i + 1] if i + 1 < len(want) and not want[i + 1].startswith("--") else None
        if a.startswith("--") and nxt is not None:
            val = "<key>" if a == "--api-key" else nxt
            ok = any(got[j] == a and j + 1 < len(got) and got[j + 1] == val for j in range(len(got)))
            if not ok:
                missing.append(f"{a} {val}" if a != "--api-key" else a)
            i += 2
            continue
        if a not in got:
            missing.append(a)
        i += 1
    return missing


def argv_extra(running: str, want: List[str]) -> List[str]:
    """**Extra** args on the running engine's command line (removed from the declaration, still on the running process).
    Only `--`-prefixed names count; the `--api-key` value is never printed."""
    want_flags = {a for a in want[1:] if a.startswith("--")}
    got = running.split()
    out: List[str] = []
    for i, a in enumerate(got):
        if not a.startswith("--") or a in want_flags:
            continue
        nxt = got[i + 1] if i + 1 < len(got) and not got[i + 1].startswith("--") else None
        out.append(a if (nxt is None or a == "--api-key") else f"{a} {nxt}")
    return out


def settings_drift(current: Mapping, want: Mapping) -> List[str]:
    """Fields where the running engine's `/v1/settings` `current` disagrees with the declaration ->
    `["apc_checkpoint_entries=2 (declared 8)", ...]`. Numbers compare numerically (12 equals 12.0); a field missing on the
    running engine also counts as a mismatch."""
    out: List[str] = []
    for k in sorted(want):
        w, got = want[k], current.get(k, "<missing>")
        if isinstance(w, bool) or isinstance(got, bool):
            same = got is w
        elif isinstance(w, (int, float)) and isinstance(got, (int, float)):
            same = float(got) == float(w)
        else:
            same = got == w
        if not same:
            out.append(f"{k}={got} (declared {w})")
    return out


def cli_hint(deploy) -> str:
    """Prefix for fix commands: run this repo's CLI from the host's checkout (with this deploy config)."""
    return "cd %s && bin/local-llm" % deploy.repo_dir


def parse_launchctl_list(text: str) -> Tuple[str, ...]:
    """`launchctl list` output -> all registered labels (pure function; skips the header line)."""
    out: List[str] = []
    for ln in (text or "").splitlines():
        parts = ln.split()
        if len(parts) >= 3 and parts[2] != "Label":
            out.append(parts[2])
    return tuple(out)


def update_scheduler(update_app: str, pm2: Optional[Mapping[str, str]],
                     launchd: Optional[Sequence[str]]) -> Tuple[str, str]:
    """Where the scheduled update job `<engine_app>-update` is registered (pure function): present in pm2 (including a
    stopped cron) or a launchd timer with the same name / suffix `.<name>` counts as registered.
    -> `("ok"|"missing"|"unknown", detail)`."""
    if pm2 is not None and update_app in pm2:
        return "ok", "pm2 (%s)" % (pm2[update_app] or "registered")
    if launchd is not None:
        hit = next((lb for lb in launchd if lb == update_app or lb.endswith("." + update_app)), None)
        if hit:
            return "ok", "launchd (%s)" % hit
    if pm2 is None and launchd is None:
        return "unknown", "cannot read pm2 or launchd"
    return "missing", "not registered (neither in pm2 nor in launchd)"


def judge(*, deploy, deploy_err: str = "", pm2: Optional[Mapping[str, str]], keys: Mapping,
          probe: Optional[Mapping], engine_cmdline: Optional[str] = None, engine_want: Optional[List[str]] = None,
          engine_ps_title: str = "", engine_settings: Optional[Mapping] = None,
          engine_settings_want: Optional[Mapping] = None,
          engine_files: Optional[Mapping[str, Optional[str]]] = None,
          engine_files_want: Optional[Mapping[str, str]] = None,
          launchd_labels: Optional[Sequence[str]] = None) -> List[Row]:
    """Pure function. `pm2` = `{app name: status}`, None = pm2 unreadable; `probe` = the result of `probe_proxy()`
    (None = not probed)."""
    if deploy_err or deploy is None:
        return [Row("serve", "deploy", "deploy config loads and is valid", "", UNJUDGEABLE, why=deploy_err or "no deploy config given")]
    where = f"on {deploy.machine}: "
    cfg = "--config %s" % deploy.path
    rows: List[Row] = []
    probs = D.problems(deploy)
    want_deploy = "%s / %s" % (deploy.model.id, deploy.profile.name)
    if probs:
        rows.append(Row("serve", "deploy", want_deploy, "; ".join(probs), DRIFT,
                        fix=where + "update the model profile / deploy config (see docs/design/deploy-config.md)"))
    else:
        rows.append(Row("serve", "deploy", want_deploy, want_deploy, MATCH))
    callers = keys.get("callers") or {}
    missing = (["engine key"] if not keys.get("engine_key") else []) + \
        ["hash of %s" % n for n, v in sorted(callers.items()) if not v.get("hash")]
    pending = [n for n, v in sorted(callers.items()) if v.get("handoff_pending")]
    want_keys = "engine key + every caller's hash present"
    if missing:
        rows.append(Row("serve", "keys", want_keys, "missing " + ", ".join(missing), DRIFT,
                        fix=where + "%s serve keys init %s (for hashes supplied by the caller: %s serve keys set-hash "
                                    "--caller <name> --sha256 <hex> %s)"
                        % (cli_hint(deploy), cfg, cli_hint(deploy), cfg)))
    elif pending:
        rows.append(Row("serve", "keys", want_keys, "complete; first-handoff key not yet picked up: " + ", ".join(pending), PENDING,
                        why="handoff file %s/<caller>.key still exists -- the caller picks it up, stores it in its own "
                            "secret store, then deletes it" % deploy.key_dir))
    else:
        rows.append(Row("serve", "keys", want_keys, "complete", MATCH))
    apps = [deploy.engine_app, deploy.proxy_app]
    start_fix = where + "cd %s && pm2 start deploy/%s/ecosystem.config.js && pm2 save" % (deploy.repo_dir, deploy.machine)
    for app in apps:
        if pm2 is None:
            rows.append(Row(app, "pm2", "online", "", UNJUDGEABLE, why="cannot read pm2 jlist"))
            continue
        st = pm2.get(app)
        if st == "online":
            rows.append(Row(app, "pm2", "online", "online", MATCH))
        else:
            rows.append(Row(app, "pm2", "online", st or "(not registered)", DRIFT,
                            why="see logs: pm2 logs %s --lines 50" % app, fix=start_fix))
    engine_up = pm2 is not None and pm2.get(deploy.engine_app) == "online"
    restart = where + "pm2 restart %s" % deploy.engine_app
    if engine_up and (engine_want or engine_ps_title):
        if engine_cmdline is None:
            rows.append(Row(deploy.engine_app, "argv", "started from the current declaration", "", UNJUDGEABLE,
                            why="cannot read the running engine's command line (no pid in pm2 jlist / ps failed)"))
        elif engine_ps_title:
            cur_title = engine_cmdline.strip()
            if cur_title == engine_ps_title:
                rows.append(Row(deploy.engine_app, "argv", "process title " + engine_ps_title, "consistent", MATCH))
            else:
                rows.append(Row(deploy.engine_app, "argv", "process title " + engine_ps_title, cur_title[:80], PENDING,
                                why="engine process title is not the declared %s (engine switched but not restarted yet) -- "
                                    "restart once at a quiet moment" % engine_ps_title,
                                fix=restart))
        else:
            miss, extra = argv_drift(engine_cmdline, engine_want), argv_extra(engine_cmdline, engine_want)
            if miss or extra:
                got = "; ".join(filter(None, ["missing " + ", ".join(miss) if miss else "",
                                              "extra " + ", ".join(extra) if extra else ""]))
                rows.append(Row(deploy.engine_app, "argv", "started from the current declaration", got, PENDING,
                                why="the engine was started with old args (code deploys do not restart it) -- restart once at a "
                                    "quiet moment (cold load ~40-50s, callers get 503 meanwhile)",
                                fix=restart))
            else:
                rows.append(Row(deploy.engine_app, "argv", "started from the current declaration", "consistent", MATCH))
    if engine_up and engine_settings_want:
        if engine_settings is None:
            rows.append(Row(deploy.engine_app, "settings", "started from the current declaration", "", UNJUDGEABLE,
                            why="cannot read the running engine's /v1/settings (engine not answering / engine key unreadable)"))
        else:
            sd = settings_drift(engine_settings, engine_settings_want)
            if sd:
                rows.append(Row(deploy.engine_app, "settings", "started from the current declaration", ", ".join(sd), PENDING,
                                why="the engine was started with old settings (the ones passed via env; code deploys do not "
                                    "restart it) -- restart once at a quiet moment", fix=restart))
            else:
                rows.append(Row(deploy.engine_app, "settings", "started from the current declaration", "consistent", MATCH))
    if engine_up and engine_files_want:
        fd = files_drift(engine_files_want, engine_files or {})
        if fd:
            rows.append(Row(deploy.engine_app, "config", "started from the current declaration", "; ".join(fd), PENDING,
                            why="the file the engine read at start (Strata's run config) differs from the current declaration "
                                "-- restart once at a quiet moment (serve engine rewrites it from the current declaration)",
                            fix=restart))
        else:
            rows.append(Row(deploy.engine_app, "config", "started from the current declaration", "consistent", MATCH))
    if deploy.strata_root:
        upd_app = deploy.engine_app + "-update"
        u_st, u_detail = update_scheduler(upd_app, pm2, launchd_labels)
        if u_st == "ok":
            rows.append(Row(upd_app, "schedule", "scheduled update registered (pm2 or launchd)", u_detail, MATCH))
        elif u_st == "unknown":
            rows.append(Row(upd_app, "schedule", "scheduled update registered (pm2 or launchd)", "", UNJUDGEABLE, why=u_detail))
        else:
            rows.append(Row(upd_app, "schedule", "scheduled update registered (pm2 or launchd)", u_detail, DRIFT,
                            why="the deploy config has a strata block but the scheduled update is in neither pm2 nor launchd; "
                                "Strata auto-update has silently stopped",
                            fix=where + "cd %s && pm2 start deploy/%s/ecosystem.config.js --only %s && pm2 save"
                                % (deploy.repo_dir, deploy.machine, upd_app)))
    if probe is None:
        rows.append(Row(deploy.proxy_app, "healthz", "ok", "", UNJUDGEABLE, why="not probed"))
    elif probe.get("ok"):
        eng = (probe.get("body") or {}).get("engine") or {}
        rows.append(Row(deploy.proxy_app, "healthz", "ok", f"ok (engine {eng.get('status')})", MATCH))
    else:
        got = probe.get("error") or f"http {probe.get('http')}"
        rows.append(Row(deploy.proxy_app, "healthz", "ok", got, DRIFT, why=render_probe(probe),
                        fix=where + "%s health --json %s" % (cli_hint(deploy), cfg)))
    return rows


def launchd_labels() -> Optional[Tuple[str, ...]]:
    """All labels registered in macOS `launchctl list`; not macOS or the command failed -> None."""
    if sys.platform != "darwin":
        return None
    try:
        r = subprocess.run(["/bin/launchctl", "list"], capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_launchctl_list(r.stdout) if r.returncode == 0 else None


def pm2_jlist() -> Optional[list]:
    try:
        r = subprocess.run([nodebin.find("pm2") or "pm2", "jlist"], capture_output=True, text=True, timeout=60,
                           env=nodebin.node_env(), encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return nodebin.parse_jlist(r.stdout) if r.returncode == 0 else None


def pm2_statuses(data: Optional[list]) -> Optional[Dict[str, str]]:
    if data is None:
        return None
    return {p.get("name"): (p.get("pm2_env") or {}).get("status") for p in data if p.get("name")}


def engine_cmdline(data: Optional[list], app: str) -> Optional[str]:
    """Command line of the engine's pid (`ps -o command=`; it execve'd into the inference server, same pid). Unreadable -> None."""
    pid = next((p.get("pid") for p in data or () if p.get("name") == app), None)
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        r = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                           encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").strip()
    return out if r.returncode == 0 and out else None


def engine_settings(deploy, engine_key: str) -> Optional[Dict[str, object]]:
    """`current` from the running engine's `GET /v1/settings` (read-only; needs the engine key, which only this host has).
    Unreadable -> None."""
    if not engine_key:
        return None
    conn = http.client.HTTPConnection(C.ENGINE_HOST, deploy.engine_port, timeout=C.ENGINE_HEALTH_TIMEOUT_S)
    try:
        conn.request("GET", "/v1/settings", headers={"Authorization": f"Bearer {engine_key}"})
        r = conn.getresponse()
        body = r.read(1 << 20)
        if r.status != 200:
            return None
        cur = json.loads(body.decode("utf-8", "replace")).get("current")
        return cur if isinstance(cur, dict) else None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def want_argv(deploy) -> List[str]:
    return EN.argv(deploy.model, deploy.profile, home=deploy.home, venv_bin=deploy.venv_bin, host=C.ENGINE_HOST,
                   port=deploy.engine_port, engine_key="<key>", slots=C.ENGINE_SLOTS, dirs=deploy.engine_dirs())[0]


def files_drift(want: Mapping[str, str], on_disk: Mapping[str, Optional[str]]) -> List[str]:
    """Files written before engine start (Strata's run config) that disagree with the current declaration ->
    `["<path> missing", "<file>: a / b differ", ...]` (pure function).
    `serve engine` rewrites them on every start => what is on disk is what the running engine read; a mismatch = the
    declaration changed and the engine has not been restarted. JSON compares parsed values (whitespace ignored)."""
    out: List[str] = []
    for path in sorted(want):
        got = on_disk.get(path)
        if got is None:
            out.append("%s missing" % path)
            continue
        try:
            w, g = json.loads(want[path]), json.loads(got)
        except ValueError:
            w, g = want[path], got
        if w == g:
            continue
        if isinstance(w, dict) and isinstance(g, dict):
            keys = sorted(k for k in set(w) | set(g) if w.get(k) != g.get(k))
            out.append("%s: %s differ" % (os.path.basename(path), " / ".join(keys)))
        else:
            out.append("%s content differs" % os.path.basename(path))
    return out


def _read_or_none(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def collect(deploy) -> Dict[str, object]:
    jl = pm2_jlist()
    pm2 = pm2_statuses(jl)
    dirs = deploy.engine_dirs()
    files_want = EN.files(deploy.model, deploy.profile, host=C.ENGINE_HOST, port=deploy.engine_port,
                          slots=C.ENGINE_SLOTS, dirs=dirs)
    http_sw = EN.settings_want(deploy.model, deploy.profile)
    file_sw = {} if http_sw else EN.live_settings_want(deploy.model, deploy.profile, host=C.ENGINE_HOST,
                                                       port=deploy.engine_port, slots=C.ENGINE_SLOTS, dirs=dirs)
    facts: Dict[str, object] = {"pm2": pm2, "engine_cmdline": engine_cmdline(jl, deploy.engine_app),
                                "keys": K.status(deploy), "engine_want": want_argv(deploy),
                                "engine_ps_title": EN.ps_title(deploy.profile),
                                "engine_settings_want": http_sw or file_sw,
                                "engine_settings": None, "engine_files_want": files_want,
                                "engine_files": {p: _read_or_none(p) for p in files_want},
                                "launchd_labels": launchd_labels() if deploy.strata_root else None}
    if (pm2 or {}).get(deploy.engine_app) == "online":
        if http_sw:
            facts["engine_settings"] = engine_settings(deploy, K.read_engine_key(deploy.key_dir))
        elif file_sw:
            facts["engine_settings"] = EN.read_live_settings(deploy.profile, dirs)
    facts["probe"] = probe_proxy(deploy.health_url())
    return facts


def summary_line(rows: List[Row]):
    """`(status word, one-line summary)` (shape: see `_internal.rows.render_oneline`)."""
    return render_oneline(MARKER, rows, skip_note="nothing to reconcile",
                          ok_note="deploy config consistent, keys complete, both processes running, proxy and engine answering")


def stall_alert_s(context_window: int) -> float:
    """A streaming request that "has not produced a single byte from the engine for this long" = stuck (seconds; pure
    function): the time to first token for a full-window input (the same floor the client uses to estimate its first-byte
    timeout, `client.core.first_byte_timeout`) + `config.SLOT_STALL_MARGIN_S`. Follows the window when it changes
    (rationale in the header comment of `config.SLOT_HELD_ALERT_S`)."""
    from local_llm.client.core import first_byte_timeout  # noqa: PLC0415
    return first_byte_timeout(int(context_window)) + C.SLOT_STALL_MARGIN_S


def sched_problems(body: Optional[Mapping], *, stall_s: Optional[float] = None) -> List[str]:
    """The scheduler snapshot in a `/healthz` answer -> a plain-language problem list (pure function).
    - A request holding a slot is "stuck" (there are only `ENGINE_SLOTS` slots, so both sides block; rules in the header
      comment of `config.SLOT_HELD_ALERT_S`): streaming ones (snapshot has `stream` / `idle_s` and `stall_s` =
      `stall_alert_s(window)` is given) by "time without a byte" > `stall_s`, or hold time > `config.SLOT_HELD_HARD_S`;
      others (non-streaming / old snapshot without those fields / no `stall_s`) by hold time > `config.SLOT_HELD_ALERT_S`;
    - a "caller x priority" is starving (`starved`) -> the anti-starvation leg did not work.
    Seen in one tick != alert: the operator feeds it into the sustained-failure gate. Missing / malformed snapshot -> no
    verdict (empty)."""
    q = (body or {}).get("queue") if isinstance(body, Mapping) else None
    if not isinstance(q, Mapping):
        return []
    out: List[str] = []
    for r in q.get("running") or ():
        if not isinstance(r, Mapping):
            continue
        age, idle = r.get("age_s"), r.get("idle_s")
        who = f"{r.get('caller')}/{r.get('priority')}"
        if r.get("stream") is True and isinstance(idle, (int, float)) and stall_s is not None:
            if idle > stall_s:
                out.append(f"an engine slot is held by a streaming request from {who} with no byte for {int(idle)}s"
                           f" (> {int(stall_s)}s = time to first token for a full-window input; stuck; queued requests get 503)")
            elif isinstance(age, (int, float)) and age > C.SLOT_HELD_HARD_S:
                out.append(f"an engine slot has been held by a streaming request from {who} for {int(age)}s"
                           f" (> {int(C.SLOT_HELD_HARD_S)}s: keeps emitting but never finishes, a runaway; queued requests get 503)")
        elif isinstance(age, (int, float)) and age > C.SLOT_HELD_ALERT_S:
            out.append(f"an engine slot has been held by a request from {who} for {int(age)}s"
                       f" (> {int(C.SLOT_HELD_ALERT_S)}s, stuck; queued requests get 503)")
    starved = [str(c) for c in q.get("starved") or ()]
    if starved:
        out.append("background is starving: " + ", ".join(starved) + " (anti-starvation did not catch it up)")
    return out


#: Per-tick verdict words.
T_NOT_DEPLOYED, T_STOPPED, T_OK, T_FAILING, T_UNKNOWN = "not-deployed", "stopped", "ok", "failing", "unknown"


def tick_state(deploy, facts: Mapping) -> tuple:
    """Collected facts -> `(verdict word, plain-language reason, apps to pm2 restart)` (pure function).
    ⛔ Three cases are neither reported nor touched: pm2 unreadable (`unknown`) / not deployed yet (no app in pm2 at all) /
    some app is `stopped` (stopped on purpose: during an A/B or a switch-over)."""
    pm2 = facts.get("pm2")
    if pm2 is None:
        return T_UNKNOWN, "cannot read pm2", []
    apps = [deploy.engine_app, deploy.proxy_app]
    registered = [a for a in apps if a in pm2]
    if not registered:
        return T_NOT_DEPLOYED, "", []
    if any(pm2.get(a) == "stopped" for a in registered):
        return T_STOPPED, "", []
    problems, heal = [], []
    for a in apps:
        st = pm2.get(a)
        if st is None:
            problems.append(f"{a} not in pm2 (only half registered)")
        elif st == "errored":
            problems.append(f"{a} crash loop (pm2 errored)")
            heal.append(a)
        elif st != "online":
            problems.append(f"{a} status {st}")
    if not problems:
        probe = facts.get("probe") or {}
        if not probe.get("ok"):
            problems.append("proxy / engine unhealthy: " + render_probe(probe))
        else:
            problems += sched_problems(probe.get("body"), stall_s=stall_alert_s(deploy.model.context_window))
    return (T_FAILING, "; ".join(problems), heal) if problems else (T_OK, "", [])


def pm2_restart(apps: List[str]) -> bool:
    try:
        r = subprocess.run([nodebin.find("pm2") or "pm2", "restart", *apps], capture_output=True, text=True,
                           timeout=120, env=nodebin.node_env(), encoding="utf-8", errors="replace")
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def tick(deploy, facts: Mapping, *, heal: Optional[Callable[[List[str]], bool]] = pm2_restart) -> Dict[str, object]:
    """The once-per-tick self-healing leg: apps whose crash loop exhausted into `errored` get one more `pm2 restart` (pm2's
    own autorestart handles ordinary crashes).
    `heal=None` = judge only (`healed` always empty, `would_heal` lists what would have been restarted; ⛔ never claim
    "already restarted" in the alert without an actual restart).
    -> `{word, why, healed: [apps actually restarted...], would_heal, heal_ok, alert_text}`; whether to DM is decided by
    the operator's sustained-failure gate."""
    word, why, to_heal = tick_state(deploy, facts)
    healed: List[str] = list(to_heal) if (heal is not None and to_heal) else []
    ok = heal(healed) if healed else None
    return {"word": word, "why": why, "healed": healed, "would_heal": list(to_heal), "heal_ok": ok,
            "alert_text": alert_text(deploy, why, healed) if word == T_FAILING else ""}


def alert_text(deploy, why: str, healed: List[str]) -> str:
    where = f"on {deploy.machine}: "
    cli, cfg = cli_hint(deploy), "--config %s" % deploy.path
    lines = [f"The local model service on {deploy.machine} (local_llm: {deploy.model.id} / {deploy.profile.name}) has been "
             f"unhealthy for several ticks: {why}",
             "",
             ("Already tried: pm2's own crash auto-restart + one more pm2 restart per tick of the errored "
              + ", ".join(healed) + "; still not fixed.")
             if healed else "Already tried: pm2's own crash auto-restart; still unhealthy for several ticks.",
             f"What to do (all on {deploy.machine}):",
             f"  {where}pm2 logs {deploy.engine_app} --lines 80 --nostream ; pm2 logs {deploy.proxy_app} --lines 80 --nostream",
             f"  {where}{cli} serve check {cfg} && {cli} serve keys status {cfg}",
             f"  {where}pm2 restart {deploy.engine_app} {deploy.proxy_app}",
             f"  (if it is only an engine slot held by one request / background starving: first check body.queue of "
             f"{where}{cli} health --json {cfg}, then restart only the proxy {where}pm2 restart {deploy.proxy_app} -- this "
             f"drops that request and frees the slot, and the engine cancels it; no engine reload needed)"]
    return "\n".join(lines)
