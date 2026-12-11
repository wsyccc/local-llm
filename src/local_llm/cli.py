# -*- coding: utf-8 -*-
"""local-llm -- this repo's only command-line entry point (`bin/local-llm` / `python -m local_llm`). Design docs: server
`docs/design/serve.md`, client `docs/design/client.md`, Pi `docs/design/agent.md`.

Server (on the host; `--config` = deploy config, defaults to env `LOCAL_LLM_DEPLOY`):
    local-llm serve engine   --config F            start the resident engine (called by pm2; execve's into the engine, loopback only)
    local-llm serve proxy    --config F            start the auth-forwarding layer (called by pm2; listens on the LAN, identifies
                                                   callers by key, queues, accounts separately)
    local-llm serve keys status|init --config F    are the keys there / fill them in (⛔ never prints a key)
    local-llm serve keys set-hash --caller N --sha256 HEX --config F
                                                   rotation: accepts only the new key's sha256 (this repo never sees plaintext;
                                                   no proxy restart needed)
    local-llm serve check    --config F [--json] [--tick] [--heal]
                                                   health check (rules in serve/health.py); --tick adds the per-tick verdict +
                                                   alert text; --heal runs pm2 restart on errored apps
    local-llm serve pm2-env  --config F [--json]    are Claude session variables frozen on the two apps (key names only;
                                                   rc 0 clean / 1 frozen / 3 cannot tell)
    local-llm serve pm2-env  --unset-sh            print one unset line (session-family keys of this shell, for eval; use before
                                                   running pm2 by hand)
    local-llm serve usage    --config F [--days N] [--json]
    local-llm serve sched-log --config F [--minutes N] [--json]
                                                   read back scheduler events (admit / release / preempt / timeout / starvation
                                                   start-end; reconstruct who held the slots)
    local-llm serve pf render --out DIR --config F / serve pf selfcheck --phase before|after|restored --config F [--json]
    local-llm serve bench    --config F --profile P --case kind=file ... [--vision N | --vision-digits D1,D2...] [--out F]
    local-llm serve engine-update --config F [--apply] [--allow-major] [--json]
                                                   one Strata auto-update tick (check for a new version / auto-upgrade minor
                                                   versions + health check + rollback / ask the owner about major versions)
    local-llm serve isolation-probe --config F
    local-llm serve fairness-probe  --config F [--seconds N] [--bg-workers K] [--interval S]
Callers (any allowlisted machine):
    local-llm capabilities --base-url URL [--json]       server capabilities (no key needed)
    local-llm health       --base-url URL [--json]       proxy /healthz (no key needed)
    local-llm estimate FILE... --max-tokens N [--window W | --base-url URL]
    local-llm ask --base-url URL --key-file F --caller N --purpose P --max-tokens N --budget-s S
                  --priority auto|interactive|background|batch [--thinking E] [--instruction TEXT|@FILE] [--input-file F] [--image F]
                  [--stream] [--json]
    local-llm web-search --base-url URL --key-file F --caller N --purpose P --query TEXT|@FILE --budget-s S [--json]
                                                   one web search (through the proxy to the NAS's SearXNG; no model involved;
                                                   docs/design/websearch.md)
    local-llm pi ensure [--home DIR]                    install the pinned Pi version (self-heals if missing)
    local-llm pi run --base-url URL --key-file F --caller N --priority P --cwd D --prompt TEXT|@FILE
                  --deadline-s S --max-requests N (--kind K | --thinking E) [--tools a,b] [--workdir D] [--json]
                                                   let the local model do a multi-step job with Pi (agent/pi/session.py)
    local-llm sandbox check [--json]                    local code-sandbox check: one escape attempt per wall
                                                   (rc 0 all sealed / 1 a wall leaks / 3 cannot start)
    local-llm sandbox run --code TEXT|@FILE [--input name=file ...] [--json]
                                                   run some Python in the sandbox (manual testing; models go through
                                                   agent/sandbox.py::python_tool)

rc: 0 success; 1 probe / measurement failed; 2 usage error; 3 precondition not met (bad deploy config, port taken, key missing...).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

RC_OK, RC_FAIL, RC_USAGE, RC_PRE = 0, 1, 2, 3


def _deploy(args):
    from local_llm.serve import deploycfg as D  # noqa: PLC0415
    path, _src = D.resolve_path(getattr(args, "config", "") or "")
    if not path:
        raise SystemExit(_die("a deploy config is required: --config <deploy/<machine>/serve.json> (or env %s)" % D.CONFIG_ENV, RC_USAGE))
    try:
        return D.load(path)
    except D.ConfigError as e:
        raise SystemExit(_die("bad deploy config: %s" % e, RC_PRE))


def _die(msg: str, rc: int) -> int:
    print("local-llm: %s" % msg, file=sys.stderr)
    return rc


def _print(obj, as_json: bool, text: str = "") -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2) if as_json or not text else text)


# ── serve ─────────────────────────────────────────────────────────────────────
#: Before starting the engine, how long (seconds) to wait on a trial read of each required file. macOS: a pm2-started process
#: reading an external volume for the first time blocks in open() until someone clicks "Allow" (TCC "Removable Volumes";
#: hit on friday 2026-11-29). ⛔ Never let the engine hang there silently (pitfall
#: docs/pitfalls/ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md).
READ_PROBE_TIMEOUT_S = 10.0


def blocked_paths(paths, *, timeout_s: float = READ_PROBE_TIMEOUT_S, opener=open) -> List[str]:
    """The entries of `paths` that cannot be opened within `timeout_s` seconds (blocked). Directories are skipped; files
    that fail to open with an error do not count -- missing ones are reported by the `required_paths` step.
    Each one is trial-read (one byte) in a daemon thread; blocked threads are simply abandoned (they die with the process)."""
    import threading  # noqa: PLC0415
    out: List[str] = []
    for p in paths:
        if os.path.isdir(p):
            continue
        done = threading.Event()

        def probe(path=p, ev=done):
            try:
                with opener(path, "rb") as fh:
                    fh.read(1)
            except OSError:
                pass
            ev.set()
        threading.Thread(target=probe, daemon=True).start()
        if not done.wait(timeout_s):
            out.append(p)
    return out


def cmd_engine(args) -> int:
    from local_llm import engines as EN  # noqa: PLC0415
    from local_llm.serve import bench as B, config as C, keys as K  # noqa: PLC0415
    d = _deploy(args)
    ek = K.ensure_engine_key(d.key_dir)
    if not ek:
        return _die("cannot read or create the engine key (%s)" % d.key_dir, RC_PRE)
    from local_llm._internal.atomicio import write_text_atomic  # noqa: PLC0415
    try:
        dirs = EN.pin_dirs(d.profile, d.engine_dirs())      # this engine start uses exactly one Control version (argv / files / workdir agree)
        argv, extra = EN.argv(d.model, d.profile, home=d.home, venv_bin=d.venv_bin, host=C.ENGINE_HOST,
                              port=d.engine_port, engine_key=ek, slots=C.ENGINE_SLOTS, dirs=dirs)
        missing = [p for p in EN.required_paths(d.model, d.profile, dirs) if not os.path.exists(p)]
        files = EN.files(d.model, d.profile, host=C.ENGINE_HOST, port=d.engine_port, slots=C.ENGINE_SLOTS, dirs=dirs)
        workdir = EN.cwd(d.model, d.profile, dirs)
    except ValueError as e:
        return _die("cannot start the engine: %s" % e, RC_PRE)
    if not os.access(argv[0], os.X_OK):
        return _die("engine executable not found at %s (deploy config venv / strata.root not installed?)" % argv[0], RC_PRE)
    if missing:
        return _die("files the engine needs are missing: %s (model not installed into the deploy config's omlx.model_dir / "
                    "strata.data_dir? see docs/design/operations.md)" % ", ".join(missing), RC_PRE)
    stuck = blocked_paths(EN.required_paths(d.model, d.profile, dirs))
    if stuck:
        from local_llm._internal import nodebin  # noqa: PLC0415
        node = nodebin.find("node") or "the node that runs pm2"
        return _die("reading these files blocked (>%ss): %s -- most likely macOS privacy permissions: the node running pm2 lacks "
                    "\"Removable Volumes\" / Full Disk Access and the system is waiting for someone to click \"Allow\". On %s: "
                    "System Settings -> Privacy & Security -> Full Disk Access -> add %s, then pm2 restart %s"
                    % (int(READ_PROBE_TIMEOUT_S), ", ".join(stuck), d.machine, os.path.realpath(node) if node.startswith("/") else node,
                       d.engine_app), RC_PRE)
    for path, text in files.items():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_text_atomic(path, text)
    env = dict(os.environ)
    env.update(extra)
    print("local-llm serve engine: starting %s / %s: %s" % (d.model.id, d.profile.name, " ".join(B.redact_argv(argv))),
          file=sys.stderr, flush=True)
    if workdir:
        os.chdir(workdir)
    os.execve(argv[0], argv, env)
    return RC_FAIL  # pragma: no cover  (execve does not return)


def cmd_engine_update(args) -> int:
    """One Strata auto-update tick (rules in serve/strataupdate.py; run periodically by the pm2 cron app `<engine_app>-update`).
    rc: 0 = no new version / upgraded / asked the owner / no action this tick / recovered after an interruption;
    1 = upgrade went wrong (rolled back, or rollback failed) / strata update did not switch / failed to notify the owner when needed;
    3 = this host's resident engine is not Strata."""
    from local_llm.serve import strataupdate as SU  # noqa: PLC0415
    d = _deploy(args)
    if not d.strata_root:
        return _die("this host's deploy config has no strata block (%s / %s); nothing to update" % (d.model.id, d.profile.name), RC_PRE)
    out = SU.run(d, apply=args.apply, allow_major=args.allow_major)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("[local-llm engine-update] %s %s%s" % (out["verdict"], json.dumps(out.get("steps"), ensure_ascii=False),
                                                     (" problems: " + "; ".join(out["problems"])) if out["problems"] else ""))
    bad = out["verdict"] in (SU.V_ROLLED_BACK, SU.V_FAILED, SU.V_UPDATE_ERROR) or out.get("notify_failed")
    return RC_FAIL if bad else RC_OK


def cmd_proxy(args) -> int:
    from local_llm.serve import proxy as PX  # noqa: PLC0415
    return PX.main(_deploy(args))


def cmd_keys(args) -> int:
    """⛔ There is no path here that prints a key, and none may be added."""
    from local_llm.serve import keys as K  # noqa: PLC0415
    d = _deploy(args)
    if args.action == "status":
        st = K.status(d)
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return RC_OK if st["ok"] else RC_PRE
    if args.action == "init":
        done = K.init(d)
        print(json.dumps({"done": done, "status": K.status(d)}, ensure_ascii=False, indent=2))
        return RC_PRE if done.get("errors") else RC_OK
    if args.action == "set-hash":
        try:
            K.set_hash(d.key_dir, args.caller, args.sha256, deploy=d)
        except ValueError as e:
            return _die("keys set-hash: %s" % e, RC_USAGE)
        print(json.dumps({"ok": True, "caller": args.caller, "sha256_prefix": args.sha256.strip().lower()[:8]},
                         ensure_ascii=False))
        return RC_OK
    return RC_USAGE


def cmd_check(args) -> int:
    from local_llm.serve import health as H  # noqa: PLC0415
    d = _deploy(args)
    facts = H.collect(d)
    rows = H.judge(deploy=d, pm2=facts["pm2"], keys=facts["keys"], probe=facts["probe"],
                   engine_cmdline=facts["engine_cmdline"], engine_want=facts["engine_want"],
                   engine_ps_title=facts["engine_ps_title"],
                   engine_settings=facts["engine_settings"], engine_settings_want=facts["engine_settings_want"],
                   engine_files=facts["engine_files"], engine_files_want=facts["engine_files_want"],
                   launchd_labels=facts["launchd_labels"])
    status, line = H.summary_line(rows)
    out = {"status": status, "line": line, "machine": d.machine, "rows": [r.as_dict() for r in rows]}
    if args.tick or args.heal:
        out["tick"] = H.tick(d, facts, heal=H.pm2_restart if args.heal else None)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(line)
    return RC_OK


def cmd_pm2_env(args) -> int:
    """The Claude session family in the pm2 env (rules in `_internal/nodebin.py`). ⛔ Only key names, never values (they
    include messaging tokens).
    `--unset-sh`: print one `unset ...` line (session-family keys of this shell, for `eval`; use before running pm2 by hand);
    otherwise check whether they are frozen on the deploy config's two apps."""
    from local_llm._internal import nodebin as N  # noqa: PLC0415
    if args.unset_sh:
        print(N.unset_sh(os.environ))
        return RC_OK
    from local_llm.serve import health as H  # noqa: PLC0415
    d = _deploy(args)
    jl = H.pm2_jlist()
    if jl is None:
        return _die("cannot read pm2 jlist (pm2 not on PATH / daemon will not start) -- cannot tell", RC_PRE)
    apps = {}
    for app in (d.engine_app, d.proxy_app):
        proc = next((p for p in jl if isinstance(p, dict) and p.get("name") == app), None)
        apps[app] = None if proc is None else N.frozen_session_keys(proc)
    missing = [a for a, ks in apps.items() if ks is None]
    dirty = [a for a, ks in apps.items() if ks]
    # `--only`: while other apps are running, `pm2 start <ecosystem>` would restart them (merging the shell's env), so only
    # start the ones just deleted
    fix = ("on %s, re-register at a quiet moment (a pm2 restart does not clear it; the engine takes minutes to reload): "
           "cd %s && eval \"$(bin/local-llm serve pm2-env --unset-sh)\""
           " && pm2 delete %s && pm2 start deploy/%s/ecosystem.config.js --only %s && pm2 save"
           % (d.machine, d.repo_dir, " ".join(dirty), d.machine, ",".join(dirty))) if dirty else ""
    out = {"machine": d.machine, "apps": apps, "clean": not dirty and not missing, "fix": fix}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for a, ks in apps.items():
            print("%s: %s" % (a, "not in pm2" if ks is None else
                              ("%d session-family keys frozen: %s" % (len(ks), ", ".join(ks)) if ks else "clean")))
        if fix:
            print(fix)
    return RC_PRE if missing else (RC_FAIL if dirty else RC_OK)


def cmd_usage(args) -> int:
    from local_llm.serve import usage as U  # noqa: PLC0415
    d = _deploy(args)
    summ = U.summarize(d.usage_dir, days=args.days)
    _print(summ, args.json, "\n".join(U.render_summary(summ)))
    return RC_OK


def cmd_sched_log(args) -> int:
    import datetime as _dt  # noqa: PLC0415
    from local_llm.serve import usage as U  # noqa: PLC0415
    from local_llm.serve import config as C  # noqa: PLC0415
    keep_min = C.USAGE_KEEP_DAYS * 24 * 60
    if not (0 < args.minutes <= keep_min):                  # nan / inf / negative / beyond retention all rejected here (nan compares False)
        return _die("--minutes must be in (0, %d] (logs are kept %d days)" % (keep_min, C.USAGE_KEEP_DAYS), RC_USAGE)
    d = _deploy(args)
    now = _dt.datetime.now(_dt.timezone.utc)
    try:
        evs = U.read_sched(d.usage_dir, since=now - _dt.timedelta(minutes=args.minutes), until=now)
    except OSError as e:
        return _die("cannot read the scheduler event log (%s): %s" % (type(e).__name__, e), RC_PRE)
    _print(evs, args.json, "\n".join(U.render_sched(evs)))
    return RC_OK


def cmd_pf(args) -> int:
    from local_llm.serve import pf as PF  # noqa: PLC0415
    d = _deploy(args)
    if args.action == "render":
        if not args.out:
            return _die("pf render needs --out DIR", RC_USAGE)
        try:
            files = PF.write_bundle(os.path.abspath(args.out), d)
        except PermissionError as e:
            return _die("pf render: %s" % e, RC_PRE)
        print(PF.owner_commands(files, d))
        return RC_OK
    if not args.phase:
        return _die("pf selfcheck needs --phase %s" % "|".join(PF.PHASES), RC_USAGE)
    results = PF.run_probes(PF.probes(d))
    rc, lines = PF.judge(args.phase, results, health_url=d.health_url())
    if args.json:
        print(json.dumps({"phase": args.phase, "ok": rc == 0, "lines": lines,
                          "results": [{"name": r.probe.name, "expect": r.probe.expect, "outcome": r.outcome,
                                       "detail": r.detail} for r in results]}, ensure_ascii=False, indent=2))
    else:
        print("\n".join(lines))
    return RC_OK if rc == 0 else RC_FAIL


def cmd_bench(args) -> int:
    from local_llm.serve import bench as B  # noqa: PLC0415
    d = _deploy(args)
    if args.profile not in d.model.profiles:
        return _die("--profile must be one of: %s" % ", ".join(d.model.profiles), RC_USAGE)
    cases = []
    for spec in args.case or []:
        kind, _, path = spec.partition("=")
        if kind not in B.CASE_PROMPTS or not path:
            return _die("--case must look like <%s>=<file>, got %r" % ("|".join(B.CASE_PROMPTS), spec), RC_USAGE)
        with open(path, encoding="utf-8", errors="replace") as fh:
            cases.append((os.path.basename(path), kind, fh.read()))
    digits = [x for x in (args.vision_digits or "").split(",") if x]
    if any(not x.isdigit() for x in digits):
        return _die("--vision-digits only takes comma-separated digit strings", RC_USAGE)
    res = B.run(d, args.profile, cases, vision_trials=args.vision, vision_digits=digits, max_tokens=args.max_tokens,
                log_dir=args.log_dir)
    text = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    if res.get("rc") == RC_PRE:
        return RC_PRE
    return RC_FAIL if res.get("error") else RC_OK


def cmd_isolation(args) -> int:
    from local_llm.serve import isolation as I  # noqa: PLC0415
    res = I.run(_deploy(args))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return RC_OK if res.get("ok") else (RC_PRE if res.get("precondition") else RC_FAIL)


def cmd_fairness(args) -> int:
    from local_llm.serve import fairprobe as FP  # noqa: PLC0415
    if args.seconds <= 0 or args.bg_workers < 1 or args.interval <= 0:
        return _die("--seconds / --interval must be > 0, --bg-workers at least 1", RC_USAGE)
    res = FP.run(_deploy(args), seconds=args.seconds, bg_workers=args.bg_workers, fg_interval_s=args.interval)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return RC_OK if res.get("ok") else (RC_PRE if res.get("precondition") else RC_FAIL)


# ── callers ───────────────────────────────────────────────────────────────────
def _base_url(args) -> str:
    if args.base_url:
        return args.base_url
    if getattr(args, "config", ""):
        return _deploy(args).base_url()
    raise SystemExit(_die("--base-url (proxy URL http://<host>:<port>/v1) or --config is required", RC_USAGE))


def cmd_capabilities(args) -> int:
    from local_llm.client import capabilities as CAPS  # noqa: PLC0415
    import dataclasses  # noqa: PLC0415
    try:
        caps = CAPS.fetch(_base_url(args), timeout=10)
    except CAPS.CapsError as e:
        return _die("cannot fetch server capabilities (%s): %s" % (e.kind, e), RC_FAIL)
    d = dataclasses.asdict(caps)
    _print(d, args.json, "%s (window %d, vision %s, thinking efforts %s, priorities %s)" % (
        caps.model_id, caps.context_window, "yes" if caps.vision else "no", "/".join(caps.thinking_efforts) or "—",
        "/".join(caps.priorities)))
    return RC_OK


def cmd_health(args) -> int:
    from local_llm.client import reach as R  # noqa: PLC0415
    from local_llm.serve import health as H  # noqa: PLC0415
    got = H.probe_proxy(R.health_url(_base_url(args)))
    _print(got, args.json, H.render_probe(got))
    return RC_OK if got.get("ok") else RC_FAIL


def _read_arg(v: str) -> str:
    if v.startswith("@"):
        with open(v[1:], encoding="utf-8", errors="replace") as fh:
            return fh.read()
    return v


def cmd_estimate(args) -> int:
    from local_llm.client import capabilities as CAPS, context as X  # noqa: PLC0415
    window = args.window
    if not window:
        try:
            window = CAPS.fetch(_base_url(args), timeout=10).context_window
        except CAPS.CapsError as e:
            return _die("needs --window, or reachable server capabilities: %s" % e, RC_PRE)
    out = []
    for p in args.files:
        with open(p, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        out.append({"file": p, "chars": len(text), "est_tokens": X.estimate_tokens(text)})
    res = {"files": out, "window": window, "max_tokens": args.max_tokens,
           "input_budget": X.input_budget(args.max_tokens, window=window)}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return RC_OK


def cmd_ask(args) -> int:
    from local_llm.client import context as X, core as CL  # noqa: PLC0415
    client = CL.Client(base_url=_base_url(args), key=args.key_file, caller=args.caller)
    content: list = []
    if args.instruction:
        content.append(CL.text_part(_read_arg(args.instruction)))
    if args.input_file:
        with open(args.input_file, encoding="utf-8", errors="replace") as fh:
            content.append(CL.text_part(fh.read()))
    for img in args.image or []:
        with open(img, "rb") as fh:
            content.append(CL.image_part(fh.read()))
    if not content:
        return _die("ask needs at least one of --instruction / --input-file / --image", RC_USAGE)
    msgs = [{"role": "user", "content": content}]
    prio = args.priority
    if prio == "auto":
        try:
            caps = client.capabilities()
        except Exception as e:  # noqa: BLE001
            return _die("--priority auto needs the server capabilities: %s" % e, RC_PRE)
        prio = CL.ask_priority(X.message_tokens(msgs)[0], args.max_tokens,
                               interactive_queue_wait_s=caps.queue_wait_max_s.get("interactive", 0.0))
    on_delta = (lambda s: (sys.stdout.write(s), sys.stdout.flush())) if args.stream and not args.json else None
    r = client.chat(msgs, purpose=args.purpose, max_tokens=args.max_tokens, budget_s=args.budget_s, priority=prio,
                    thinking=args.thinking or None, stream=args.stream, on_delta=on_delta)
    if args.json:
        print(json.dumps({"ok": r.ok, "text": r.text, "failure": r.failure, "advice": r.advice,
                          "stop_reason": r.stop_reason, "detail": r.detail, "retry_after_s": r.retry_after_s,
                          "priority": prio, "usage": r.usage, "duration_s": r.duration_s, "seed": r.seed},
                         ensure_ascii=False, indent=2))
    elif on_delta is None:
        print(r.text if r.ok else "✗ %s (%s): %s" % (r.failure, r.stop_reason, r.detail))
    else:
        print("" if r.ok else "\n✗ %s (%s): %s" % (r.failure, r.stop_reason, r.detail))
    return RC_OK if r.ok else RC_PRE


def cmd_web_search(args) -> int:
    from local_llm.agent import websearch as WSA  # noqa: PLC0415
    from local_llm.client import core as CL  # noqa: PLC0415
    import dataclasses  # noqa: PLC0415
    client = CL.Client(base_url=_base_url(args), key=args.key_file, caller=args.caller)
    try:
        query = _read_arg(args.query).strip()
    except OSError as e:
        return _die("web-search: cannot read the --query file (%s)" % type(e).__name__, RC_USAGE)
    if not query:
        return _die("web-search needs --query (text or @file)", RC_USAGE)
    try:
        r = client.web_search(query, purpose=args.purpose, budget_s=args.budget_s)
    except ValueError as e:
        return _die("web-search: %s" % e, RC_USAGE)
    if args.json:
        out = dict(dataclasses.asdict(r), advice=r.advice)
        out.pop("query", None)                          # ⛔ never echo the query (caller transcripts / logs would capture it; the caller knows what it searched)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(WSA.render(r.results, r.unresponsive_engines) if r.ok else "✗ %s: %s" % (r.failure, r.detail))
    return RC_OK if r.ok else RC_PRE


def cmd_pi(args) -> int:
    from local_llm.agent.pi import install as PI  # noqa: PLC0415
    res = PI.ensure(home=args.home, log=lambda s: print(s, file=sys.stderr))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return RC_OK if res.get("ok") else RC_PRE


def cmd_pi_run(args) -> int:
    import tempfile  # noqa: PLC0415
    from local_llm.agent.pi import session as SE  # noqa: PLC0415
    from local_llm.client import core as CL  # noqa: PLC0415
    if bool(args.kind) == bool(args.thinking):
        return _die("pi run needs exactly one of --kind (thinking effort chosen by task type) or --thinking (explicit effort)", RC_USAGE)
    client = CL.Client(base_url=_base_url(args), key=args.key_file, caller=args.caller)
    thinking = args.thinking
    if args.kind:
        try:
            caps = client.capabilities()
        except Exception as e:  # noqa: BLE001
            return _die("--kind needs the server capabilities (which thinking efforts it accepts): %s" % e, RC_PRE)
        try:
            thinking = SE.thinking_for(args.kind, caps.thinking_efforts)
        except ValueError as e:
            return _die(str(e), RC_USAGE)
    tools = [t.strip() for t in args.tools.split(",") if t.strip()] if args.tools else None
    workdir = args.workdir or tempfile.mkdtemp(prefix="local-llm-pi-")
    try:
        res = SE.run_once(client, prompt=_read_arg(args.prompt), cwd=args.cwd, priority=args.priority, thinking=thinking,
                          workdir=workdir, deadline_s=args.deadline_s, max_requests=args.max_requests, tools=tools,
                          log=lambda s: print(s, file=sys.stderr))
    except ValueError as e:
        return _die(str(e), RC_USAGE)
    res["thinking"] = thinking
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["final_text"] if res["ok"] else "✗ stopped at %s: %s" % (res["stage"], res["why"]))
        print("— workdir %s" % workdir, file=sys.stderr)
    return RC_OK if res["ok"] else (RC_PRE if res["stage"] != "run" else RC_FAIL)


def cmd_sandbox_check(args) -> int:
    from local_llm.agent import sandbox as SB  # noqa: PLC0415
    res = SB.check()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for r in res["probes"]:
            print("%s %-28s want=%-14s got=%s" % ("✓" if r["ok"] else "✗", r["probe"], r["want"], r["got"]))
        print("OK every sandbox wall held" if res["ok"] else "✗ %s" % res["why"])
    if res["ok"]:
        return RC_OK
    return RC_PRE if (not res["probes"] or res.get("unavailable")) else RC_FAIL


def cmd_sandbox_run(args) -> int:
    import pathlib  # noqa: PLC0415
    from local_llm.agent import sandbox as SB  # noqa: PLC0415
    inputs = {}
    for item in args.input or ():
        name, sep, path = item.partition("=")
        if not sep or not name or not path:
            return _die("--input must be name=file (got %r)" % item, RC_USAGE)
        inputs[name] = pathlib.Path(os.path.expanduser(path))
    try:
        r = SB.run_python(_read_arg(args.code), inputs=inputs)
    except (ValueError, OSError) as e:
        return _die(str(e), RC_USAGE)
    print(json.dumps(r.to_dict(), ensure_ascii=False, indent=2) if args.json else SB.for_model(r))
    return RC_OK if r.ok else (RC_PRE if r.kind == SB.KIND_UNAVAILABLE else RC_FAIL)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="local-llm", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="verb")
    sv = sub.add_parser("serve", help="server commands on the host").add_subparsers(dest="sverb")

    def with_config(p):
        p.add_argument("--config", default="", help="deploy config path (default: env LOCAL_LLM_DEPLOY)")
        return p
    with_config(sv.add_parser("engine")).set_defaults(fn=cmd_engine)
    with_config(sv.add_parser("proxy")).set_defaults(fn=cmd_proxy)
    p = with_config(sv.add_parser("keys"))
    p.add_argument("action", choices=("status", "init", "set-hash"))
    p.add_argument("--caller", default="", help="for keys set-hash: caller name")
    p.add_argument("--sha256", default="", help="for keys set-hash: sha256 of the new key (64 hex chars)")
    p.set_defaults(fn=cmd_keys)
    p = with_config(sv.add_parser("check"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--tick", action="store_true", help="add the per-tick verdict (ok/failing/stopped/not-deployed/unknown) + alert text")
    p.add_argument("--heal", action="store_true", help="like --tick, plus one pm2 restart of errored apps")
    p.set_defaults(fn=cmd_check)
    p = with_config(sv.add_parser("pm2-env"))
    p.add_argument("--unset-sh", action="store_true", help="only print one unset line (Claude session-family keys in this shell; "
                                                           "for eval, before running pm2 by hand)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_pm2_env)
    p = with_config(sv.add_parser("usage"))
    p.add_argument("--days", type=int, default=7, help="summarize the last N days (default 7)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_usage)
    p = with_config(sv.add_parser("sched-log"))
    p.add_argument("--minutes", type=float, default=60.0, help="read back the last N minutes (default 60; times are UTC)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_sched_log)
    p = with_config(sv.add_parser("pf"))
    p.add_argument("action", choices=("render", "selfcheck"))
    p.add_argument("--out", default="", help="for pf render: target directory (the owner then runs its install.sh with sudo)")
    p.add_argument("--phase", default="", choices=("", "before", "after", "restored"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_pf)
    p = with_config(sv.add_parser("bench"))
    p.add_argument("--profile", required=True, help="engine profile name from the model profile")
    p.add_argument("--case", action="append", help="<summary|compress>=<input file>, repeatable")
    p.add_argument("--vision", type=int, default=1, help="number of vision probe runs (default 1; 0 = skip)")
    p.add_argument("--vision-digits", default="", help="fixed digit strings for the vision probe (comma-separated; overrides --vision)")
    p.add_argument("--max-tokens", type=int, default=800)
    p.add_argument("--log-dir", default="", help="where engine logs go (default: system temp dir)")
    p.add_argument("--out", default="", help="also save the result JSON here")
    p.set_defaults(fn=cmd_bench)
    p = with_config(sv.add_parser("engine-update"))
    p.add_argument("--apply", action="store_true", help="actually upgrade to a new minor version (while the engine is idle; "
                                                        "health check afterwards, roll back on failure); omitted = check and ask only")
    p.add_argument("--allow-major", action="store_true", help="also upgrade major versions (major.minor changed) -- only with owner approval")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_engine_update)
    with_config(sv.add_parser("isolation-probe")).set_defaults(fn=cmd_isolation)
    p = with_config(sv.add_parser("fairness-probe"))
    p.add_argument("--seconds", type=float, default=240.0, help="how long to apply load (default 240; the engine is saturated meanwhile)")
    p.add_argument("--bg-workers", type=int, default=2, help="concurrent long background requests (default 2)")
    p.add_argument("--interval", type=float, default=8.0, help="seconds between short foreground requests (default 8)")
    p.set_defaults(fn=cmd_fairness)

    def with_target(p):
        p.add_argument("--base-url", default="", help="proxy URL http://<host>:<port>/v1")
        p.add_argument("--config", default="", help="or: take the URL from the deploy config")
        return p
    p = with_target(sub.add_parser("capabilities"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_capabilities)
    p = with_target(sub.add_parser("health"))
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_health)
    p = with_target(sub.add_parser("estimate"))
    p.add_argument("files", nargs="+")
    p.add_argument("--max-tokens", type=int, required=True)
    p.add_argument("--window", type=int, default=0, help="context window (omitted = ask the server)")
    p.set_defaults(fn=cmd_estimate)
    p = with_target(sub.add_parser("ask"))
    p.add_argument("--key-file", required=True, help="key file (permissions must be 600)")
    p.add_argument("--caller", required=True)
    p.add_argument("--purpose", required=True)
    p.add_argument("--max-tokens", type=int, required=True)
    p.add_argument("--budget-s", type=float, required=True)
    p.add_argument("--priority", required=True, choices=("auto", "interactive", "background", "batch"))
    p.add_argument("--thinking", default="", help="thinking effort (one of the server's thinking.efforts; omitted = off)")
    p.add_argument("--instruction", default="", help="text or @file")
    p.add_argument("--input-file", default="")
    p.add_argument("--image", action="append")
    p.add_argument("--stream", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ask)
    p = with_target(sub.add_parser("web-search"))
    p.add_argument("--key-file", required=True, help="key file (permissions must be 600)")
    p.add_argument("--caller", required=True)
    p.add_argument("--purpose", required=True, help="short machine-readable name (goes into the proxy usage log; the query does not)")
    p.add_argument("--query", required=True, help="query: text or @file (⛔ no secrets / private data: it goes to external search engines)")
    p.add_argument("--budget-s", type=float, required=True, help="max wait for this call (seconds)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_web_search)
    pv = sub.add_parser("pi").add_subparsers(dest="pverb")
    p = pv.add_parser("ensure")
    p.add_argument("--home", default="", help="install location (default ~/.local/share/local_llm/pi/<version>)")
    p.set_defaults(fn=cmd_pi)
    p = with_target(pv.add_parser("run"))
    p.add_argument("--key-file", required=True, help="key file (permissions must be 600)")
    p.add_argument("--caller", required=True)
    p.add_argument("--priority", required=True, help="priority (one of the server's priorities; agent sessions usually use background)")
    p.add_argument("--cwd", required=True, help="directory Pi works in (its reads / writes / commands all land here)")
    p.add_argument("--prompt", required=True, help="the job: text or @file")
    p.add_argument("--deadline-s", type=float, required=True, help="wall-clock limit (seconds); the whole process group is reaped at the deadline")
    p.add_argument("--max-requests", type=int, required=True, help="max model requests; beyond that the relay refuses and Pi wraps up")
    p.add_argument("--kind", default="", help="task type -> thinking effort (agent/pi/session.py::KIND_THINKING)")
    p.add_argument("--thinking", default="", help="or: explicit thinking effort (off, or one of the server's thinking.efforts)")
    p.add_argument("--tools", default="", help="only enable these tools (comma-separated; omitted = Pi's built-in read / bash / edit / write ...)")
    p.add_argument("--workdir", default="", help="where relay logs / event stream / this run's config go (omitted = a new temp dir, printed on stderr)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_pi_run)
    sb = sub.add_parser("sandbox", help="run model-written Python in an isolated sandbox (agent/sandbox.py)").add_subparsers(dest="sbverb")
    p = sb.add_parser("check")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_sandbox_check)
    p = sb.add_parser("run")
    p.add_argument("--code", required=True, help="code to run: text or @file")
    p.add_argument("--input", action="append", help="input file name=path (repeatable; read-only at input/<name> in the sandbox)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_sandbox_run)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "fn", None):
        ap.print_help()
        return RC_USAGE
    return args.fn(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
