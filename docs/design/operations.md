# Host operations: pm2, health check, keys, pf, benchmarks, probes, alerts

> **Who reads this**: people / agents maintaining the service on the host (currently friday). All commands run in the host's checkout (`cd ~/Work/Auto/local_llm`),
> with the deploy config passed as `--config deploy/friday/serve.json` (or env `LOCAL_LLM_DEPLOY`).
> **All rules live in code** (code names relative to `src/local_llm/`): health check `serve/health.py`, keys `serve/keys.py`, pf `serve/pf.py`, benchmarks `serve/bench.py` /
> `serve/probe.py`, probes `serve/isolation.py` / `serve/fairprobe.py`, usage `serve/usage.py`. How the service itself works: [serve.md](serve.md);
> every deploy config key: [deploy-config.md](deploy-config.md).
> Command exit codes in general (`cli.py` header): 0 success; 1 probe / benchmark failed; 2 usage error; 3 precondition not met (bad deploy config, port taken, key missing…).

## 1. Resident processes (pm2)

| app (deploy config `pm2`) | Runs | Restart cost | When to restart |
|---|---|---|---|
| `local-llm-engine` | `bin/local-llm serve engine` → `execve` into the inference server (loopback only) | cold load ~40–50s (~10s with a warm page cache); all in-flight generations are cut and callers get 503 meanwhile | only when `serve check` reports `[argv]` / `[settings]` PENDING, on a profile switch or a model profile change -- **done by a human at an idle moment** |
| `local-llm-proxy` | `bin/local-llm serve proxy` (auth forwarding + queueing + accounting + spawning the embedding worker + the web search gate, which ssh'es to SearXNG on the NAS) | ~1 second; in-flight / queued requests get a 503 with `Retry-After` (drain, [serve.md](serve.md) §4.4) | after code updates, deploy config changes, adding callers |
| `local-llm-engine-update` | only when the resident profile is Strata: a pm2 cron (deploy config `strata.update_cron`) runs one tick of `serve engine-update --apply` and exits (§11) | not resident | no restart needed; after changing the cron, `pm2 delete` + `pm2 start` (include it in the §1.1 commands) |

```bash
pm2 start deploy/friday/ecosystem.config.js && pm2 save      # start (two apps generated from serve.json)
pm2 logs --lines 80 --nostream local-llm-proxy                # proxy log (includes the embedding worker's [local-llm-embed] lines)
pm2 logs --lines 80 --nostream local-llm-engine               # engine log (prefill / decode / Generation cancelled)
pm2 restart local-llm-proxy                                   # after a code / config change
pm2 restart local-llm-engine local-llm-proxy                  # after a profile switch / model profile change (both: the proxy must reload for the capabilities endpoint to follow)
pm2 delete local-llm-engine local-llm-proxy && pm2 save       # tear down
```

- ⛔ Never hook `local-llm-engine` into any "restart on new commit" automation (every reload re-reads 28GB of weights and cuts in-flight generations).
- The embedding worker is **not in pm2**: the proxy spawns it on demand and it exits on its own when idle ([embedding.md](embedding.md) §2).
- Code updates use only `pm2 restart <app name>` (without `--update-env`). ⛔ Do not use `pm2 restart|reload|startOrReload deploy/friday/ecosystem.config.js`,
  and do not add `--update-env`: those merge the **entire** env of the invoking shell into the app, bypassing `filter_env` (§1.1).

### 1.1 No Claude session variables frozen into the pm2 env

pm2 freezes **the env of the invoking shell** into the app, and later code-update restarts "merge, never delete": run pm2 once from a Claude session (or a script it started) and `CLAUDECODE` /
`CLAUDE_CODE_SESSION_ID` / messaging-channel tokens … stay attached to the service forever (and land in `dump.pm2`). On 2026-11-01 each of friday's two apps had 13 of them frozen in.
Pitfall card `docs/pitfalls/deploy/pm2-freezes-the-callers-env-into-the-app.md`; name list `_internal/nodebin.py::SESSION_ENV_TOKENS`
(including the dev harness's dispatch-session marker `HARNESS_AUTODEV_DISPATCH`, since 2026-11-02: resident processes are never dispatch sessions, and a frozen marker makes tools that read it believe they are in one).

- Preventing new freezes: every app's `filter_env` in the ecosystem file includes this list (filtered out on `pm2 start <ecosystem>`); the places where this repo invokes pm2 itself (the per-tick self-heal
  `pm2 restart`, the health check's `pm2 jlist`) strip the session family via `nodebin.node_env`. Before invoking pm2 by hand, run in that shell
  `eval "$(bin/local-llm serve pm2-env --unset-sh)"`.
- Inspect: `bin/local-llm serve pm2-env --config deploy/friday/serve.json [--json]` -- which session-family keys are frozen into the two apps (**key names only**; both the top-level
  `pm2_env` and `pm2_env.env` are checked). rc 0 clean / 1 found (plus a pasteable fix command) / 3 cannot tell (pm2 unreadable, app missing).
- Clean: **only re-registering cleans it** (`pm2 delete` + `pm2 start`; code-update restarts and `--update-env` do not). The engine takes minutes to reload and in-flight generations are cut ⇒
  done by a human at an idle moment (Gideon and the dev harness's batch jobs both use it):

```bash
cd ~/Work/Auto/local_llm
eval "$(bin/local-llm serve pm2-env --unset-sh)"            # strip the session family from this shell; running it again should print ":"
pm2 delete local-llm-engine local-llm-proxy
pm2 start deploy/friday/ecosystem.config.js --only local-llm-engine,local-llm-proxy && pm2 save   # with Strata there is also local-llm-engine-update (§11): delete and start it together
bin/local-llm serve pm2-env --config deploy/friday/serve.json   # rc 0 = both apps clean
bin/local-llm health --config deploy/friday/serve.json          # after the cold load: OK when proxy and engine are up
bin/local-llm serve check --config deploy/friday/serve.json     # [local-llm] OK
```

## 2. Keys (`bin/local-llm serve keys …`; ⛔ this repo has no code path that prints a key)

```bash
bin/local-llm serve keys status --config deploy/friday/serve.json     # presence of each item (presence only: no values, no refresh commands run); complete = rc 0, missing = rc 3
bin/local-llm serve keys init --config deploy/friday/serve.json       # fill in (idempotent, existing items untouched): engine key, first-time handover for handoff callers, one hash_refresh_cmd refresh
bin/local-llm serve keys set-hash --caller gideon --sha256 <64 hex chars> --config deploy/friday/serve.json   # rotation: accepts only the new key's hash
```

- File layout (all in deploy config `key_dir`, dir 700, files 600): `engine.key` (plaintext, only for the local engine / worker) · `<caller>.sha256` (64 hex chars, or a JSON cache
  refreshed from elsewhere) · `<caller>.key` (first-time handover plaintext, written once; the caller **deletes it itself** after collecting) · `probe.lock` (probe lock). Table in the `serve/keys.py` header.
- The caller computes the hash (on the **caller's** machine, handing over only the hash):

  ```bash
  printf %s "$NEW_KEY" | shasum -a 256
  ```
- `set-hash` refuses: names not in the deploy config / probe callers / callers with `hash_refresh_cmd` (their source of truth is elsewhere; rotate there and the proxy refreshes on its own) → rc 2.
  The proxy rereads hashes by file mtime, **no restart needed**.
- Shape of `keys status`: `{key_dir, engine_key, callers: {<name>: {hash, fetched_at, source: refresh_cmd or file, handoff_pending}}, dir_mode, ok}`;
  `keys init` prints `{"done": {key_dir, created, refreshed, errors}, "status": …}`; any errors → rc 3.
- Rotating the engine key: delete `<key_dir>/engine.key` → `pm2 restart local-llm-engine local-llm-proxy` (both read-or-create via `keys.ensure_engine_key` at startup; O_EXCL lets only one create it).

## 3. Health check: `bin/local-llm serve check` (logic in `serve/health.py::judge`)

```bash
bin/local-llm serve check --config deploy/friday/serve.json           # one line: [local-llm] <OK|PENDING|DRIFT|UNKNOWN|SKIP> [ok=N pending=N drift=N unknown=N] <text>
bin/local-llm serve check --config deploy/friday/serve.json --json    # {"status","line","machine","rows":[{subject,facet,want,got,verdict,why,fix}]}
```

| Row | Checks | When wrong |
|---|---|---|
| `serve[deploy]` | deploy config self-consistency (`deploycfg.problems`: was the resident profile's peak measured at the current window, is the host address in the allowlist) | DRIFT + fix the model profile / deploy config |
| `serve[keys]` | engine key, each real caller's hash present | missing → DRIFT + `keys init` / `set-hash` command; all present but a first-time handover file not yet collected → PENDING |
| `<engine_app>[pm2]` / `<proxy_app>[pm2]` | running in pm2 | DRIFT + `pm2 start deploy/<host>/ecosystem.config.js` |
| `<engine_app>[argv]` | was the running engine process started from the **current** declaration (`engines.argv`; missing args `health.argv_drift`, extra args `health.argv_extra`; key values ignored on both sides) | PENDING + `pm2 restart <engine_app>` (code updates do not restart the engine; a changed declaration needs a human restart) |
| `<engine_app>[settings]` | the settings carried via env that the command line does not show (APC): asks the running engine `GET /v1/settings` (`health.settings_drift` against `engines.settings_want`) | same as above; unreadable = cannot tell |
| `<engine_app>[config]` | only for engines started from written files (Strata): does the run config written by `serve engine` before startup match the current declaration (`health.files_drift` against `engines.files`; Control upgraded, profile changed, engine not restarted → mismatch) | PENDING + `pm2 restart <engine_app>` |
| `<proxy_app>[healthz]` | does the proxy answer, and does the engine behind it answer (`health.probe_proxy`, timeout `health.probe_timeout_s()`) | DRIFT + `bin/local-llm health --json` |

- Every `fix` names **which host** and gives a command that can be pasted directly. Cannot tell ≠ consistent (UNKNOWN is stricter than PENDING).
- rc is always 0 (the verdict is in the output); only an unreadable deploy config gives 2 / 3.

## 4. pf allowlist (macOS kernel layer; needs sudo, run by the owner)

```bash
bin/local-llm serve pf render --out /tmp/llm-pf --config deploy/friday/serve.json && sudo /bin/sh /tmp/llm-pf/install.sh
sudo /bin/sh /tmp/llm-pf/uninstall.sh                                   # revert
bin/local-llm serve pf selfcheck --phase after --config deploy/friday/serve.json --json   # does it work right now (no sudo, safe to run anytime)
curl -s -m 20 -o /dev/null -w '%{http_code}\n' http://10.0.0.9:18080/healthz          # from a host not on the allowlist: 403 before install, 000 after
```

- `pf render` only renders (rules / LaunchDaemon / `install.sh` / `uninstall.sh`) and prints the commands to paste; the output directory must be owned by you (tightened to 700: the scripts inside run as root),
  otherwise → rc 3. ⛔ This repo never escalates privileges itself; all three self-checks in `install.sh` run `bin/local-llm serve pf selfcheck` as the rendering user with the python used at render time (⛔ repo Python never runs as root).
- `install.sh` in order: ① pre-install baseline `--phase before` (local host via LAN address → proxy → engine 200, local loopback to the engine works, allowlisted hosts in `pf_probes` get 200); failure → rc 3,
  **pf untouched**; ② install rules + LaunchDaemon, `pfctl -o none -a <anchor> -f`, `-E` if pf is off (token recorded), bootstrap the LaunchDaemon (bounded retries);
  ③ post-install self-check `--phase after` (① must still pass; the non-allowlisted host in `pf_probes` must **time out connecting**). If ② or ③ fails / Ctrl-C mid-way →
  **keep evidence first** (`diag.txt`: per-rule hit counts from `pfctl -vv -s rules` etc.) → **auto-revert** → re-verify with `--phase restored` → rc 1. rc 2 = not run with sudo.
- The rules go into a sub-anchor under `com.apple/` (the system `/etc/pf.conf` already has `anchor "com.apple/*"`; ⛔ never edit `/etc/pf.conf`, system upgrades overwrite it);
  the LaunchDaemon runs once at boot, then reinstalls the rules every `pf.REAPPLY_S` seconds and `-E`s pf if it is off (self-healing). The proxy also rejects by the same allowlist, so with pf missing / disabled only allowlisted hosts still work.
- The anchor / LaunchDaemon names and system paths (`pf.ANCHOR` / `pf.LABEL` / `RULES_INSTALL_PATH` / `PLIST_INSTALL_PATH`) match the set installed on friday on 2026-10-21
  during the harness era: ⛔ do not rename them for cosmetics (a rename means a freshly rendered "revert" cannot find the installed copy, leaving old rules in the system forever). Rule content depends only on `allowed_peers` and the proxy / engine ports
  ⇒ no reinstall needed unless those change. To revert after the render directory is gone:
  `sudo launchctl bootout system/io.example.qwen-pf; sudo rm /Library/LaunchDaemons/io.example.qwen-pf.plist /etc/pf.anchors/example-qwen; sudo pfctl -a com.apple/260.example-qwen -F all`.
- Manual probes of the proxy `/healthz` need a timeout of 15+ seconds (`curl -m 20`): the proxy queries the engine before answering `/healthz`; if that leg is down, `curl -m 5` times out first and prints 000, which looks like "the proxy is unreachable".
- **The first real install on 2026-10-21 took the service down** (full story in the `serve/pf.py` header): `table` + `pass … from <table> port 18080` + `block drop … port { 18080, 18081 }`
  made every host time out on the proxy, and even friday's loopback to the engine failed. Loopback was not exempted ⇒ proxy → engine was dropped (your own LAN address also goes over lo0);
  "the pass rule did not match" was likely a 5s-vs-5s probe misread. Fixes: both ports passed on lo0 (`no state`; ⛔ don't rely on `set skip on lo0` inside an anchor), inline address lists + `-o none`
  (the optimizer turns ≥6 inline addresses into a table), self-check timeouts longer than the proxy's engine query, evidence kept before reverting.

## 5. Benchmark one engine profile: `bin/local-llm serve bench` (`serve/bench.py`)

```bash
pm2 stop local-llm-engine                     # only one generation model at a time; bench refuses if the port is taken (rc 3), ⛔ it never kills other processes
bin/local-llm serve bench --config deploy/friday/serve.json --profile vlm-dflash2 \
    --case summary=/path/to/session.txt --case compress=/path/to/pm2.log \
    --vision-digits 327388,537660,104729 --out /tmp/bench-vlm-dflash2.json
pm2 start local-llm-engine
```

- Starts the given profile of the deploy config's model (using the deploy config's engine port and venv) → waits for readiness (each engine's `is_ready`) → warms up → runs each real case (`summary` session summary / `compress` log compression,
  prompts in `bench.CASE_PROMPTS`) → vision probe (pure Python renders a PNG of a digit string the model cannot guess; `--vision-digits` gives a fixed batch of digit strings so two profiles can be compared on accuracy with the same batch,
  otherwise `--vision N` random runs) → stops.
- Result JSON: `load_s`, `footprint_after_load` / `footprint_end` (`phys_footprint` and `_peak`), `mem_before` / `mem_after` (including swap), per case
  `prompt_tokens / completion_tokens / ttft_s / wall_s / decode_tps / engine_decode_tps / accept_len / prefill_tps / swapouts_delta / text`, per vision run
  `verdict` (`sees` exact / `partial` edit distance ≤ 2 / `blind`; `probe.vision_verdict`). rc: 0 / 1 errors / 3 port taken.
- Decode tok/s = (output tokens − 1) / (time from first to last content chunk), engine-agnostic (`probe.measure`); acceptance length is only reported by mlx-dspark.
- Write the measured peak back into the model profile: `EngineProfile.peak_gb` takes `footprint_end.phys_footprint_peak`, `peak_ctx` = the window at measurement time (⛔ never estimated; a window mismatch makes the health check report DRIFT).
  Record every A/B's commands and conclusions in `docs/models/<model>.md`.
- ⚠ The proxy keeps running during bench: it forwards caller requests to bench's engine, whose key bench generated on the fly ⇒ callers get the engine's 401 (the client classifies it as `auth`,
  not TRANSIENT). Run it at an idle moment; to be fully clean, stop the proxy too (callers then see "unreachable" = TRANSIENT).

## 6. Alerting belongs to the operator: `serve check --tick`

This repo only produces **verdicts**; the persistent-failure gate (report only after several bad ticks, once per episode) and DMs belong to the operator. On friday the dev harness calls
`local-llm serve check --heal --json` once per sync tick (self-heals errored apps first, then takes the verdict), maintains its own failure gate and DMs the owner.

```bash
bin/local-llm serve check --config deploy/friday/serve.json --tick --json    # adds "tick": {word, why, healed, would_heal, heal_ok, alert_text}
bin/local-llm serve check --config deploy/friday/serve.json --heal --json    # same, and actually pm2-restarts errored apps once
```

| `tick.word` | Meaning | What the operator does |
|---|---|---|
| `ok` | both apps online, proxy and engine answering, scheduler not stuck | clear the failure count |
| `failing` | an app is crash-looping (errored) / only half registered / in a wrong state / proxy or engine unhealthy / an engine slot held by one request beyond `config.SLOT_HELD_ALERT_S` / a caller starving (`health.sched_problems`) | enters the persistent-failure gate; sends `alert_text` only after several consecutive ticks (names the host, which logs to read, how to restart; for a stuck slot "restart only the proxy to free the slot") |
| `stopped` | an app was stopped deliberately (A/B, switchover in progress) | ⛔ neither report nor touch |
| `not-deployed` | no app at all in pm2 | ⛔ neither report nor touch |
| `unknown` | pm2 unreadable | ⛔ neither report nor touch (cannot tell) |

- `would_heal` = errored apps this tick judges should be restarted; `healed` = apps **actually** restarted (only with `--heal`, which is also the only time `heal_ok` has a value; `--tick` only judges,
  `healed` is always empty and the alert text never claims "already restarted"). pm2's own autorestart
  handles ordinary crashes; `--heal` only covers "crash loop exhausted into errored". In the harness era every tick was "pm2 restart errored apps once, enter the failure gate only if still bad" --
  an operator that wants to keep this self-heal leg must pass `--heal` every tick.
- Many queue 429 / 503s by themselves do **not** alert: that is designed back-pressure; they spike when a slot is stuck, and the stuck slot is reported by the row above. ⛔ A stuck slot only alerts, it is never cut automatically (it cannot tell whether it is a genuinely long legitimate request).

## 7. Migrating from the harness's `qwen-engine` / `qwen-proxy` to this repo (one-time)

**Migrated on 2026-10-25** (~1 minute of downtime, engine ready in 11s): `serve check` 7/7 OK, pf `selfcheck --phase after` passed, real requests from old and new clients 200 (embedding worker cold start 5.8s),
`serve isolation-probe` no leakage. The old apps were deleted right after verification (⚠ earlier than planned below: stopped old apps plus a reboot's `pm2 resurrect` could start two 49GB engines at once).

Prerequisites: **an agreed time window**, no long jobs on the local model (e.g. the code-review QA Pi chain on rusty), host checkout at the release tag.
**Order**: switch and verify first, then let the harness merge main (afterwards the old code is gone and rollback is no longer "pm2 start the old apps"); ⛔ old apps are only `stop`ped until then.
Old and new share key directory, usage directory, ports and allowlist ⇒ neither caller keys nor pf change (the LaunchDaemon keeps reinstalling the same rules); the ~49GB engines **cannot run side by side** ⇒ a few minutes of downtime.

```bash
cd ~/Work/Auto/local_llm && git fetch --tags && git checkout v0.1.0
bin/local-llm serve keys status --config deploy/friday/serve.json       # engine key + work / gideon hashes present → rc 0
pm2 stop qwen-engine qwen-proxy                                         # stop the old service
pm2 start deploy/friday/ecosystem.config.js && pm2 save
bin/local-llm health --config deploy/friday/serve.json                   # after the cold load: OK when proxy and engine are up
bin/local-llm serve check --config deploy/friday/serve.json             # [local-llm] OK
bin/local-llm serve pf selfcheck --phase after --config deploy/friday/serve.json   # pf still blocking
# send one real request each from the work side and Gideon (their own clients); once both work, delete the old apps:
pm2 delete qwen-engine qwen-proxy && pm2 save
```

- **Rollback** (new service won't start / real requests fail; do it immediately): `pm2 delete local-llm-engine local-llm-proxy`, then `pm2 start qwen-engine qwen-proxy && pm2 save`
  (if the old apps were already deleted, in the harness checkout run `pm2 start pm2/ecosystem.config.js --only qwen-engine,qwen-proxy && pm2 save`).
- After the switch the harness's health check / alerting calls `local-llm serve check --heal --json` (§6); its restart leg ⛔ never touches `local-llm-engine` (the harness's responsibility).

## 8. Probes (run through the resident proxy; only one at a time, a local lock in `keys.temp_callers`)

```bash
bin/local-llm serve isolation-probe --config deploy/friday/serve.json                    # prefix cache does not leak across callers (serve.md §5)
bin/local-llm serve fairness-probe --config deploy/friday/serve.json --seconds 120       # are short interactive requests still fast under long background load
```

- Both probes use the temporary callers marked `probe: true` in the deploy config: keys generated on the fly, only hashes written into the key directory, deleted afterwards (also on SIGTERM; leftovers from a previous SIGKILL are cleaned first next time);
  ⛔ real caller keys and quotas are never touched. Another probe running → rc 3. Proxy / engine unhealthy → rc 3.
- `isolation-probe` prints `{ok, a_echoed_secret, leaked_to_b, cache_exercised_across_callers, verdict, steps}`; when `cache_exercised_across_callers` is false
  the conclusion is downgraded to "the cache was not hit across callers; limited discriminating power".
- `fairness-probe` ⚠ saturates the engine meanwhile (that is the point) -- run it when there is no real work. `--bg-workers` concurrent background streaming long requests (cannot exceed the background probe caller's
  `max_pending`) + one foreground non-streaming short request every `--interval` seconds on average; pass = all foreground 200 and p95 ≤ `fairprobe.FG_P95_TARGET_S`, and background requests actually got into the engine
  (none admitted = the load never applied, the result does not count). Output `{ok, fg{n, ok_200, p50_s, p95_s, max_s, …}, bg{completed, preempted, rejected, other}, verdict, usage_now}`.
- **Three rules for experiments on a shared engine** (2026-10-22): ① long probes use the **background priority** (interactive never preempts interactive, so a 13K interactive probe blocks real requests into 503s);
  ② when judging "real traffic was slowed", subtract its own prefill; ③ freeze the base argv / env before starting (or record the engine's `GET /v1/settings` per profile) instead of deriving them from live working-tree config.

## 9. Usage

```bash
bin/local-llm serve usage --config deploy/friday/serve.json --days 7         # one line per caller: requests / failures / tokens / duration / queue p95 / immediate rejections / preemptions
bin/local-llm serve usage --config deploy/friday/serve.json --days 1 --json
```

Log shape and retention: [serve.md](serve.md) §6. ⛔ No bodies in the logs; nothing goes into any caller's store. One line per web search (`model = web_search:<purpose>`),
⛔ queries are not logged.

```bash
bin/local-llm serve sched-log --config deploy/friday/serve.json --minutes 60          # scheduler events: admit / release / preempt / timeout / starvation start·end (UTC)
bin/local-llm serve sched-log --config deploy/friday/serve.json --minutes 180 --json
```

- Use it to reconstruct events after a "caller starving" alert: who held the slot, for how long, how long the starved pair waited, who it was preempted by ([serve.md](serve.md) §4.1 / §6).
  Only starvation and starvation preemptions: `pm2 logs local-llm-proxy --lines 200 --nostream | grep -iE 'sched|starv|preempt'`.

## 10. Web search (`web_search`; design doc [websearch.md](websearch.md))

```bash
bin/local-llm capabilities --config deploy/friday/serve.json --json        # "web_search" not null = the proxy built the search gate from the deploy config
bin/local-llm web-search --config deploy/friday/serve.json --key-file ~/.config/me/llm.key --caller work \
    --purpose ops.smoke --query "python urllib.request documentation" --budget-s 45 --json   # one search (really hits the NAS)
bin/local-llm health --config deploy/friday/serve.json --json             # body.web_search: searches in the last hour, reason of the last failure
```

- After changing `web_search` in the deploy config (backend / rate limit / which callers may search) → `pm2 restart local-llm-proxy` (the engine is untouched).
- The proxy uses the pm2 user's `~/.ssh/config` to `ssh <web_search.ssh>` (`BatchMode`: key required, no password). If `last_error.kind` is
  `ssh_unreachable` → first run `ssh -o BatchMode=yes <alias> true` on the host; `upstream_down` → SearXNG on the NAS is not running (owned by the Gideon NAS agent;
  recovery steps live in the Gideon repo's knowledge base).
- Ask the Gideon side before raising the rate limit / `slots` (the NAS container only has 512m).

## 11. Strata auto-update: `bin/local-llm serve engine-update` (logic in `serve/strataupdate.py`)

Design decision (2026-11-29): Strata should keep up with releases since AI tooling moves fast; policy is "minor versions automatic, major versions ask first". When the resident profile is Strata (the deploy config has
a `strata` block), the pm2 cron app `local-llm-engine-update` runs one tick per `strata.update_cron`:

```bash
bin/local-llm serve engine-update --config deploy/friday/serve.json --json           # check only: is there a new version, auto-upgrade or ask (engine untouched)
bin/local-llm serve engine-update --config deploy/friday/serve.json --apply --json   # this is what the cron runs
bin/local-llm serve engine-update --config deploy/friday/serve.json --apply --allow-major   # major version: only after the owner approves
pm2 logs local-llm-engine-update --lines 80 --nostream                               # previous tick's JSON
```

| Checks | How it decides (`strataupdate.plan`) | Action |
|---|---|---|
| Control (the effective version: `strata_inkling.control_now`, see below) and the local Inkling engine (latest under `components/shapes/inkling2/engine/`) vs Strata's own updater verdict (`strata update --check --output json`: `strataupdate.check_argv` / `strata_offers`, read-only, installs nothing) | same → nothing; newer with the same major.minor → auto-upgrade; major.minor changed → ask only; a version that broke and was rolled back → never retried; Strata does not say `available` → neither upgrade nor ask (`not_offered`) | see below |
| The model directory pinned by this Control version (`strata_control/inkling_family.py`'s SQ-20 files / sha256) vs the model profile's `strata.sha256` | different = Strata changed the model files | notify the owner only (new files = model facts changed: re-measure and update the profile, ⛔ never swapped automatically) |

- **Only Strata decides whether there is a new version** (logic `strataupdate.strata_gate`; since 0.8.2): this repo no longer reads the feed itself. A feed version may have no package for this platform; Strata says
  `not-in-feed` and `strata update` installs nothing -- on 2026-12-04 friday stopped the engine for nothing this way (control 0.1.74.4 only had linux / windows packages; pitfall card
  `docs/pitfalls/serve/strata-update-check-is-the-only-offer.md`). When what this repo reads as "installed" differs from Strata's view, Strata wins too. `strata_status` in a tick's JSON
  is Strata's status for each of the two. `--check` fails / unrecognizable output = cannot tell: the tick is `skipped` and the engine is untouched; after `strataupdate.CHECK_ERROR_LIMIT` consecutive undecidable ticks the owner gets one DM
  (state file `check_errors` / `check_errors_told`, reset after one decidable tick).
- **One auto-upgrade tick**: acts only when the engine is ready and the proxy's `/healthz` shows no running / queued generation requests (still busy after `strataupdate.IDLE_WAIT_S` → skip this tick, `busy`) →
  **immediately** after judging idle, `pm2 stop local-llm-engine` (nothing in between; if a request slipped in, Strata's shutdown `strata_inkling.SHUTDOWN_TIMEOUT_S` covers it; callers get
  503 `engine_down` for a minute or two, same as a normal restart) → DM "starting upgrade" → `strata update --yes` (**only the parts judged automatic**: `strataupdate.update_argv` adds
  `--no-control` / `--no-engine` for the rest; Strata itself verifies signatures, checksums, test-starts, and keeps old and new versions of each engine) → `pm2 start local-llm-engine` → wait for readiness → **contract health check**
  (`strataupdate.smoke`: thinking off really does not think, thinking on thinks, tool calls, vision, JSON; directly against the engine, with request bodies rewritten the way the proxy translates them; unreachable / timeout = cannot tell, retried as a whole round once idle,
  only after `strataupdate.SMOKE_TRIES` undecidable rounds does it count as failed) → pass = DM "upgrade done".
- **One lock, one interruption marker**: only one tick at a time (`<root>/install/local-llm-update.lock`, flock; collision = `busy`). Before stopping the engine it records `in_progress` in the state file;
  if the tick is killed mid-way (SIGTERM / exception) it brings the engine back up first, and the next tick seeing the marker runs the health check; on failure with a changed version → roll back (`recovered` / `rolled_back`).
- **Where Control lives (two layouts; logic `engines/strata_inkling.py::control_now`, ported from Strata's own handover rules, additionally requiring `serve/server.py` to exist and the interpreter to be executable)**: the old layout
  has `strata update` swap the `<root>/terminal/current` symlink; the new layout (since Strata 0.2.24 / Control 0.1.72) installs into `<root>/components/control/<version>/` and writes the pointer
  `components/control/active.json`; `terminal/` stays at the install-time version, and the `strata` on PATH reads the pointer and hands over when eligible (eligibility per the code).
  This repo starts the engine (`serve engine` / `serve bench`'s Python / `server.py` / working directory, resolved once per engine start: `engines.pin_dirs`), reads versions, reads the model directory and rolls back by this single rule
  ⇒ after Control changes version, `serve check` reports `<engine>[argv]` / `[config]` PENDING and the engine picks it up on restart (the auto-upgrade tick restarts it itself). Before 2026-12-02 only
  `terminal/current` was read: friday's 04:20 tick really upgraded (the engine reported it, Control was not read), and the next two ticks read 0.1.70 back, judged "not switched" and each stopped the engine for nothing
  (pitfall card `docs/pitfalls/serve/strata-control-lives-behind-the-components-pointer.md`).
- **When whatever Control installs is unusable** (`strataupdate._mark_unusable_control`; since 0.8.3): ① the pointer points at an unusable Control (missing parts / interpreter not executable / unreadable version /
  escapes the directory; `Control.problem`) and Strata's updater does not say `available` -- what it considers "installed" is **the version in the pointer**, and it won't reinstall unless something newer exists; ② there is a pointer but the terminal version
  never hands over (unreadable VERSION / source tree; `Control.stuck`) -- Strata saying `available` does not help. In both cases the Control step records `broken`, goes into `problems`, and DMs the owner once
  (state file `asked_broken`; cleared automatically once Control is fixed, reported again if it breaks again); ⛔ the engine is never stopped for Control (the engine step is judged as usual).
- **Read Control back before the health check** (`strataupdate._control_after_update`; since 0.8.3): Strata only runs `--version` on the new package and does not check for the `serve/server.py` this repo needs ⇒ if the new version installed
  but is unusable, the read-back falls back to the terminal version (with a problem, possibly even older than before the upgrade). **The version installed in this tick** being unusable = a broken upgrade: roll back (restore / move the pointer), record `refused`, ⛔ never report "upgrade done".
  If the read-back problem existed before the upgrade (the pointer was already broken, this tick tried to fix it, but `strata update` did not run) = nothing changed; handled as "did not run" below.
- **Rollback / blocklisting only covers parts that actually changed** (`strataupdate.changed_parts`: the read-back version changed, or the Control read-back differs from before the upgrade -- the pre-upgrade one is also stored in the interruption marker
  `in_progress.before_ctl`, so recovery after interruption judges the same way): a part planned for upgrade that was not installed is ⛔ not rolled back (the pointer Strata uses is not touched, even if it was already broken) and ⛔ not blocklisted;
  it only records one `update_errors` (same as "did not run"; stops retrying only at the limit).
- **Roll back on failure**: point Control back at the old version (`strataupdate._roll_back_control`: `components/control/<old>/` complete → rewrite the pointer; otherwise `terminal/<old>/` → point the symlink back,
  and if the pointer still selects the new version / points at an unusable one, move it to `active.json.rolled-back`; read back to confirm, a wrong read-back or still pointing at an unusable one = rollback failed), delete the newly installed engine version → restart → re-check → DM "rolled back"; the version is recorded in
  `refused` in `<root>/install/local-llm-update-state.json` and never auto-tried again (to retry: delete that line and run again). Rollback also fails → DM "rollback failed too" + the commands a human must run, rc 1.
- **`strata update` itself did not run** (network down, download interrupted, its test start failed -- nothing changed): bring things back as they were, DM once, retry next tick; after
  `strataupdate.UPDATE_ERROR_LIMIT` consecutive failures for the same version it is recorded in `refused` and no longer auto-tried (`update_errors` counts live in the same state file; cleared once that version upgrades successfully, since 0.8.3).
- **Never ask twice**: each major version / new model file is asked about once (recorded under `asked` / `asked_model` in the same state file; **recorded only after the DM is sent**; not sent → rc 1 this tick, ask again next tick).
- Why automatic engine restarts are allowed here (an exception to iron rule 10 "the engine never joins automatic restarts", requested explicitly): it only acts while the engine is idle, notifies before acting, always health-checks after upgrading, always rolls back on failure,
  and restarts at most twice per tick (upgrade + rollback). ⛔ Do not extend this exception elsewhere (code updates and profile changes are still human-timed restarts, [serve.md](serve.md) §10).
- **Standby mode** (the resident engine is not Strata but the deploy config keeps the `strata` block, e.g. after friday switched to oMLX): only checks and auto-upgrades Strata Control (minor versions upgraded silently in the background + read-back verification + rollback on failure; major versions ask first); **the resident engine is not touched, no downtime, no engine contract check**.
- Notifications go through deploy config `notify_cmd` (friday: the dev harness's `notify-cli dm --markdown @{file}`); not configured = stdout / exit code only. rc: 0 no new version / upgraded / asked / nothing to do this tick / recovered after interruption;
  1 broken upgrade (rolled back or rollback failed) / `strata update` did not switch / a required owner notification was not delivered; 3 the deploy config has no `strata` block.
- Where Strata's own Terminal / engine / model directory live: deploy config `strata.root` / `strata.data_dir` ([deploy-config.md](deploy-config.md) §3.1).
- ⚠ When the model is on an external volume, the node running pm2 first needs "Full Disk Access" (macOS TCC), otherwise the pm2-started engine cannot read the model (§12, pitfall card
  `docs/pitfalls/ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md`).

## 12. 2026-11-29: switchover log, 27B → Inkling-2-Mini (Strata)

- **Comparison**: the 27B side was measured 19:00–19:40 through the production proxy at batch priority (no downtime); the Inkling side was measured exclusively in a maintenance window -- 19:42 `pm2 stop local-llm-engine` (proxy kept up, callers got 503) →
  Strata started on `127.0.0.1:18090` (a second instance of this repo's new proxy code on loopback `:18091` in front of it) → runs done → 20:05 `pm2 start local-llm-engine` brought 27B back (ready in 15s), 23 minutes of downtime.
  Before the window the owner was DM'd and Gideon was notified (its runner falls back to Codex on 503 automatically and does not depend on the model id). Results: [../models/inkling-2-mini-sq20.md](../models/inkling-2-mini-sq20.md) §3–§5.
- **Switchover** (with the clean env of §1.1): fast-forward the host checkout to `v0.7.0` → `pm2 delete local-llm-engine local-llm-proxy` →
  `pm2 start deploy/friday/ecosystem.config.js --only local-llm-engine,local-llm-proxy,local-llm-engine-update && pm2 save` →
  read back `serve check` / `serve pm2-env` / `/v1/capabilities` / a real request → delete 27B (`~/models/Qwen3.8-27B-8bit`, `~/models/Qwen3.8-27B-DFlash2`, mlx-vlm's `~/venvs/qwen`).
- **Rollback** (27B deleted ⇒ re-download 28GB + the 3.6GB draft, then change serve.json back to `qwen3.8-27b-8bit` / `vlm-dflash2` + `venv`): the profile is still in the registry and its numbers still apply.
- **Hit: the pm2-started engine blocked on the external volume** (20:25): the app was `online` but Strata hung in `open()` -- macOS TCC was waiting for someone to allow "Removable Volumes" for pm2's node.
  A stand-in was started from a permitted shell (~4.5 minutes of downtime); after node got Full Disk Access it went back to pm2 on `v0.7.1` (ready in 4s, `local-llm-engine-update` first tick `current`).
  Pitfall card `docs/pitfalls/ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md`; since 0.7.1 `serve engine` test-reads with a timeout and exits rc 3 naming the permission (`cli.blocked_paths`).
- **Read-back after the switch** (20:37–20:40): `serve check` 7/7 OK (including `[config]`), `serve pm2-env` both apps clean, `/v1/capabilities` = inkling-2-mini-sq20 / strata-metal / 64K,
  `strataupdate.smoke` 5/5 on the real engine, `serve isolation-probe` no leakage (B did not hit the cache this time), Chinese-language / JSON / typical Gideon calls through the proxy 7/8 · 6/6 · 5/5,
  one real request from the dev harness (`ingest.draft`) 200 → deleted `~/models/Qwen3.8-27B-8bit`, `~/models/Qwen3.8-27B-DFlash2`, `~/venvs/qwen` (32GB freed on the internal disk).
- **0.7.1**: the vision check in the post-upgrade contract check was a streaming request (unreadable as JSON = cannot tell, which would roll back a good upgrade); changed to non-streaming; all 5 pass on the real engine.
