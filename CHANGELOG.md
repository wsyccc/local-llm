# Changelog

One section `## X.Y.Z` per release (= `local_llm.__version__`, and = the release git tag `vX.Y.Z` without the `v`): what changed and what callers need to do.
`githooks/pre-push` checks this when a tag is pushed (rule `devtools/lib/release.py`; lock `tests/test_release.py`).

## 0.9.2

2026-12-06 (three follow-ups from the 18-hour check after oMLX went live).

- **Explicit cap on the oMLX SSD KV cache**: the `omlx` block in `deploycfg` gains a required `cache_max_size` (a positive capacity such as `"512GB"`; `"auto"` is rejected);
  `engines/omlx.py` passes it as `--paged-ssd-cache-max-size` and adds it to the 8 non-sensitive `settings.json` fields checked by `settings_drift`;
  `deploy/friday/serve.json` sets `"512GB"` (a loose but finite bound on the external 1.8 TiB Thunderbolt 5 drive).
- **`serve check` now checks the `<engine_app>-update` scheduled job**: when the deploy config has a `strata` block, it verifies the scheduled update is registered in `pm2` or macOS `launchd`
  (e.g. `io.example.timer.local-llm-engine-update` after a `systimer` migration); `DRIFT` only if both are missing - catches a silent stall while supporting `launchd`-managed jobs.
- **Recalibrated the embedding memory admission threshold**: `EmbedModel.peak_gb` (4.2 GB) is already the full-batch `phys_footprint_peak` (not RSS), so
  `EMBED_MEM_HEADROOM` goes from `1.25` to `1.05` (`4516MB`) and `EMBED_FLOOR_MB` from `6144MB` to `3584MB`;
  the cold-start threshold drops from `11520MB` to `8100MB`, removing false rejections at `8.4-10.9GB` available with oMLX's 64 GB resident, while still blocking genuinely tight memory `<8.1GB`.
- **No caller changes and no pin bump needed.**

## 0.9.1

2026-12-05 (fix `serve check` falsely reporting `PENDING` for the oMLX process because of `setproctitle`).

- **Health check adapted to oMLX's `setproctitle`**: after startup oMLX calls `setproctitle("omlx-server")`, overwriting the `ps` command line. `serve check` now checks the process name
  `omlx-server` and reads 7 non-sensitive CLI arguments from oMLX's own `<base_path>/settings.json` (`host` / `port` / `model_dir` /
  `memory_guard_tier` / `max_concurrent_requests` / `ssd_cache_dir` / `hf_cache_enabled`; the `auth` block is never read) to catch startup-argument drift.
- **No caller changes and no pin bump needed.**

## 0.9.0

2026-12-05 (switch to Qwen4-35B-A3B-oQ8e-mtp on oMLX 0.8.5; measurements and controlled experiments in `docs/models/qwen4-35b-a3b-oq8e.md`).

- **New oMLX 0.8.5 engine adapter (`src/local_llm/engines/omlx.py`)**: headless foreground hosting (`omlx serve --headless`, `--max-concurrent-requests 1`,
  `--memory-guard balanced`, `--no-hf-cache`, `--paged-ssd-cache-dir`; the engine key goes through `OMLX_API_KEY`, never the command line); atomically writes
  `<base_path>/model_settings.json` before startup and includes it in the `serve check` `<engine>[config]` drift check.
- **New Qwen4-35B-A3B-oQ8e-mtp model profile (`src/local_llm/models/qwen4_35b_a3b_oq8e.py`)**: measured peak 43.0 GB at a 64K window (PLE offloaded to SSD, 0 swap,
  built-in Lightning MTP); forces `a8_prefill_enabled=False` (controlled experiments showed enabling it induces a repetition loop with high thinking at temperature 0; with it off, 4/4 converge and a 42K prefill shows no slowdown).
- **`ThinkingWire.switch_field`**: supports engines that need both a top-level boolean switch and a level (with oMLX thinking off by default, `reasoning_effort` alone does not turn thinking on; the proxy adds `enable_thinking` and maps `medium` to `high`). The caller contract is unchanged.
- **Deploy config and Strata standby auto-update**: `deploycfg.py` adds an `omlx` directory block (`model_dir` / `base_path` / `cache_dir`) and allows a non-Strata resident engine to keep a `strata` block;
  `strataupdate.py` adds a standby mode (only follows Strata Control upgrades and rollbacks in the background, without stopping the resident engine). `deploy/friday/serve.json` switches to `qwen4-35b-a3b-oq8e` / `omlx-metal` and keeps the Strata update cron.
- New pitfall cards: `docs/pitfalls/models/omlx-a8-prefill-causes-qwen4-long-thinking-loop.md`, `docs/pitfalls/models/omlx-thinking-requires-explicit-enable-thinking.md`.

What callers need to do: **neither agent-dev-harness nor Gideon needs a pin bump** (only the host gained a new engine and model; client code and the HTTP / `/v1/capabilities` contract are fully compatible).
**Host (friday)**: tidy `/Volumes/Models/omlx/` and `~/venvs/omlx` -> fast-forward the checkout to `v0.9.0` -> stop the old engine to release wired memory, re-register pm2 (`local-llm-engine` / `local-llm-proxy` / `local-llm-engine-update`), then run `serve check` / an end-to-end read-back.

## 0.8.3

2026-12-05 (follow-ups left from round 2 of the 0.8.1 dev-review). Pitfall card
`serve/strata-control-lives-behind-the-components-pointer.md` (rules / locks / mutations completed), design doc `docs/design/operations.md` §11.

- **When Control is unusable, judge it the way Strata's updater does** (`strataupdate._mark_unusable_control`): what Strata considers "installed" is the version in the pointer, not the
  terminal version this repo reads. When the pointer points at a broken version, auto-upgrade only when Strata itself says `available` (previously compared with this repo's looser version ordering, which disagreed with Strata on pre-release / 4-part versions);
  newly recognized: a pointer exists but the terminal version never hands over (VERSION unreadable / source tree, `strata_inkling.Control.stuck`) -> the Control step is `broken` and DMs once,
  and no longer stops the engine because of `available` (it could be installed but never used; previously the engine was stopped twice for nothing).
- **Read Control back after upgrading** (`strataupdate._control_after_update`): if the new version is installed but unusable (Strata does not check this repo's required `serve/server.py`) / the version went backwards -> treat it as a failed upgrade and roll back
  (repoint or move the pointer away) and record it in `refused`; previously the tick reported "upgraded" and only the next tick switched to broken, and the first upgrade into the new layout stopped the engine once more as "did not change".
  Only problems newly introduced by this tick count (a pointer that was already broken and nothing installed this tick = "did not change", retried next tick).
- **Rollback / refusal only covers parts that actually changed** (`strataupdate.changed_parts`; the interruption marker `in_progress` also stores the pre-upgrade Control, so recovery after an interruption judges the same way): when `strata update`
  only installs some parts, the parts not installed are not rolled back (the pointer Strata is using is left alone) and not refused, just one `update_errors` entry. Previously everything in the plan was rolled back and refused together.
- A complete Control version also requires an **executable** interpreter (if Strata's handover execve fails it falls back to terminal; previously this repo still picked it and `serve engine` failed to start).
- `serve bench` also resolves Control once per engine start (`engines.pin_dirs`, same as `serve engine`).
- State file `asked_broken`: cleared automatically when Control recovers (previously never cleared, so the same version breaking again was not reported); `update_errors`: a version's count is cleared once it upgrades successfully (previously "cumulative" rather than "consecutive").
- New locks: each problem branch of `control_now`, `stuck`, pre-release ordering in `version_key`, `serve engine` / `serve bench` pinning Control (mutation spec `devtools/mutation-specs/pitfalls.json`).

What callers need to do: **neither agent-dev-harness nor Gideon needs a pin bump** (only server code on the host changed; client and contract unchanged).
**Host (friday)**: just fast-forward the checkout to `v0.8.3` (the cron app `local-llm-engine-update` starts a fresh process each tick and reads the new code; no engine restart and no proxy restart needed;
`serve engine` only uses the new logic the next time the engine starts).

## 0.8.2

2026-12-04. Pitfall card `serve/strata-update-check-is-the-only-offer.md`,
design doc `docs/design/operations.md` §11.

- **Root cause**: the auto-updater read Strata's feed itself and took only `control.version`, without checking for a package for this platform. On friday the feed's Control 0.1.74.4 only had linux / windows packages,
  and Strata's own `strata update --check` said `not-in-feed`; this repo judged "0.1.73 -> 0.1.74.4 auto-upgrade" -> stopped the engine -> `strata update` rc 0 installed nothing -> "did not change",
  stopping the engine for 1-2 minutes for nothing, and the next tick would stop it again for the same version.
- **Only Strata's updater decides**: each tick first runs `strata update --check --output json` (`strataupdate.check_argv` / `parse_check` / `strata_offers`),
  and both Control and the Inkling engine are judged by its `offered` / `status`; any part it does not mark `available` neither stops the engine nor asks the owner (step recorded as `not_offered`, `strata_gate`).
  This repo's own feed-based logic (`FEED_URL` / `feed_offers` / `Env.fetch_feed`) was removed. A tick's JSON gains the key `strata_status`.
- `--check` fails / output unrecognized = cannot judge: the tick is `skipped` and the engine untouched; after `strataupdate.CHECK_ERROR_LIMIT` consecutive unreadable ticks, DM the owner once.

What callers need to do: **neither agent-dev-harness nor Gideon needs a pin bump** (only server code on the host changed; client and contract unchanged).
**Host (friday)**: just fast-forward the checkout to `v0.8.2` (the cron app `local-llm-engine-update` starts a fresh process each tick; no engine or proxy restart needed).
The `control:0.1.73` / `control:0.1.74.4` counters in `update_errors` in the state file are harmless; delete those two entries to clean up.

## 0.8.1

2026-12-02. Pitfall card `serve/strata-control-lives-behind-the-components-pointer.md`,
design doc `docs/design/operations.md` §11.

- **Root cause**: since Strata 0.2.24 (Control 0.1.72), `strata update` installs the new Control into `~/.local/share/strata/components/control/<version>/` and writes the pointer
  `components/control/active.json`, leaving `terminal/` at the originally installed version; this repo only read `terminal/current` => after the upgrade on friday it read back 0.1.70 and judged "rc 0 but version unchanged".
  After the 04:20 tick really upgraded, the cron `local-llm-engine-update` stopped the engine for 1-2 minutes on each of two more ticks (callers got 503), exited with code 1, and recorded 0.1.72 as "cannot upgrade".
- **One verdict that understands both layouts**: `engines/strata_inkling.py::control_now` (ported from Strata's handover rule `strata_cli/handover.py::find_target`: version key,
  VERSION / BUNDLE.json in the directory take precedence over the pointer; additionally requires `serve/server.py`). The auto-updater's Control version read, model catalog read, rollback
  (old version complete under `components/control/` -> repoint; otherwise relink to `terminal/<old version>`, and if the pointer still selects the new version, move it to `active.json.rolled-back`; read back afterwards to confirm),
  and the Python / `server.py` / working directory that `serve engine` uses to start Strata's server (resolved once per engine start, `engines.pin_dirs`) all use it
  => after a Control upgrade, this repo's engine really runs the new version after a restart (previously it kept running the old one).
- If the pointer points at an unusable Control (missing pieces / unreadable version) and the feed has nothing newer: the Control step is recorded as `broken` and DMs once; the engine is not stopped for Control (`strata update` would not reinstall it;
  the engine step is judged as usual).
- The engine (shape engine) is still judged from `components/shapes/<shape>/engine/`; verified correct under the new layout.

What callers need to do: **neither agent-dev-harness nor Gideon needs a pin bump** (only server code on the host changed; client and contract unchanged).
**Host (friday)**: fast-forward the checkout to `v0.8.1` (the next cron tick reads it correctly: verified with a check-only tick, `current`, engine not stopped); `serve check` will report
`local-llm-engine[argv]` / `[config]` PENDING (the running engine still uses Control 0.1.70's `server.py`) -> pick a quiet time to `pm2 restart local-llm-engine`
and switch to 0.1.72 (cold start ~8 s). The `refused: control 0.1.72` entry in the state file is harmless (it is what is installed); delete `refused` / `update_errors` to clean up.

## 0.8.0

2026-12-02 (the caller's health alert "background is starving: work/batch (starvation guard did not make it up)" fired for 11 minutes straight).
Pitfall card `serve/starved-waiter-must-be-able-to-preempt.md`, design doc `docs/design/serve.md` §4.1 / §6.

- **Root cause** (reconstructed from friday's usage log): single Gideon background streams held the slot for 7-10 minutes; the starving work/batch only waited for a free slot and never preempted => it waited out the 30 s batch queue limit, got 503 and left the queue,
  was not in the queue when the slot freed, and the next background request went straight in; the long stream's own pair also crossed the threshold and was judged "starving", becoming the non-preemptible "catching up" pair.
- **Starving requests can preempt**: a starving "caller x priority" pair may preempt any running **non-interactive** streaming request (`sched.preemptions` / `sched.can_preempt_hungry`); interactive, non-streaming and protected requests are still never preempted.
  The freed slot goes first to the request it was freed for; one cross-priority preemption per pair at a time. A pair preempted this way is recorded as owed: while owed, its admitted requests are `shielded` until they finish
  (no longer preempted across priorities by starving pairs; preemption allowed by priority still applies); the debt clears when a shielded request runs to completion lasting max(wasted time, `BG_STARVATION_S`) / the pair is quiet for `BG_DEMAND_GAP_S` /
  it hits `SLOT_HELD_HARD_S` => a long job preempted for starvation is protected when redone; the cost is that other starving pairs wait for the whole repaid job (worst case about one long job).
- **Running = being served, not starving** (`sched.starved(serving=…)`); the demand clock is not reset at the moment of preemption (after a long-running request is preempted, its pair counts as starving immediately and the retry is protected). A queued request that crosses the threshold is re-ranked on the spot; when background / batch is rejected, `Retry-After`
  is no later than the moment it would hit the threshold (`sched.come_back_by`).
- **Scheduling events are persisted**: `<usage_dir>/sched/<day>.jsonl` (admit / release / preempt / timeout / left / starvation start and end, with caller x priority, ticket id, seconds; never any content;
  `usage.SchedLog`); starvation and starvation-driven preemptions are also printed to the proxy's stderr. New command `local-llm serve sched-log --config F [--minutes N] [--json]` reads them back.
  `/healthz`'s `queue.running[]` gains `shielded`; the human-readable reason of a preempted request now says who preempted it (a higher priority request, or yielding to a starving pair); `reason` is still `preempted`.

What callers need to do: **agent-dev-harness needs no pin bump** (client, capability table and deploy config unchanged; only bump to `v0.8.0` to read scheduling events via `local_llm.serve.usage.read_sched`).
**Gideon** needs no code change: long background streams may now be preempted once by someone else's starvation (it receives `stop_reason="preempted"` / retries per `Retry-After`, same as interactive preemption; the redo is protected);
**splitting ten-minute single background requests into smaller ones is recommended** (`agent.gmail-watch` single requests of 598 s / 464 s): otherwise other starving pairs wait for the whole redo, and the starvation alert may still fire.
**Host**: fast-forward the checkout to `v0.8.0` -> `pm2 restart local-llm-proxy` (proxy code only, ~1 s; the engine does **not** need a restart).

## 0.7.1

2026-11-29 (two issues hit right after the switch).

- **`serve engine` test-reads the files it needs, with a time limit, before starting** (`cli.blocked_paths`, limit `cli.READ_PROBE_TIMEOUT_S`): on macOS, a process started by pm2 that reads an external volume for the first time blocks in
  `open()` until someone clicks "Allow" (TCC "Removable Volumes"); previously the engine app showed online but never answered. It now exits with rc 3 and the pm2 log names the blocked file and which node binary needs
  Full Disk Access. Pitfall card `ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md`.
- **Contract health check in Strata auto-update**: the image check used to carry `stream: true` (reusing `probe.vision_body`), so reading it as JSON failed = cannot judge -> a good upgrade would be rolled back;
  it is now non-streaming (`Env.chat` also always drops `stream`). All 5 checks pass against the real engine on friday.

What callers need to do: **agent-dev-harness** pins `v0.7.1` (or `v0.7.0`; the deploy-config reading is identical in both; only 0.7.x understands the new deploy config). **Gideon** needs no change.
**Host**: fast-forward the checkout to `v0.7.1`; no proxy restart (the changes are in `serve engine` and the auto-updater, used on the next engine start / next cron tick).

## 0.7.0

2026-11-29 (switch to a new model with Strata kept up to date automatically). The resident model on friday goes from **Qwen3.8-27B -> Inkling-2-Mini SQ-20**
(Strata 0.2.23 `strata-inkling` 0.1.70, Metal; model files on the external volume `/Volumes/Models/strata`); the 27B is removed. Measurements and decision: `docs/models/inkling-2-mini-sq20.md`.

- **Caller contract unchanged**: `/v1/capabilities` still has `api_version: 1`, and thinking is still the top-level `enable_thinking` / `reasoning_effort`; what changes are the values in the capability table:
  `model.id = inkling-2-mini-sq20`, `engine_profile = strata-metal`, `speculative = false`, `thinking.efforts = minimal / low / medium / high / xhigh`
  (the old low / medium / xhigh still work), and `caveats` become this model's four (reading numbers from images, code screenshots, rounding, 17-29% more tokens). The window stays 64K.
- **The proxy translates thinking fields** (`models.ThinkingWire` + `models.engine_body`, only on `serve/config.py::THINKING_WIRE_PATHS`): Strata does not read the top-level `enable_thinking` and thinks at low when no level is given
  => before forwarding they are rewritten to `reasoning_effort` (off = `none`); the run config also sets default `none` as a fallback. Pitfall card `models/strata-ignores-top-level-enable-thinking.md`.
- **New engine adapter `engines/strata_inkling.py`**: `serve engine` writes the run config (`~/.local/share/strata/install/local-llm-<model id>.json`) and then `execve`s into Strata's server; the key goes through env;
  engine adapters gain optional `files` / `required_paths` / `cwd`; `serve bench` can start the Strata profile (peak from the process-tree footprint; Strata's wired memory counted separately, see the model doc §6).
- **Deploy config**: new keys `strata` (`root` / `data_dir` / `update_cron`, required when the resident profile is Strata) and `notify_cmd`; `venv` is now required only for mlx profiles. `Deploy.engine_dirs()`;
  for Strata models `served_model()` = the model id. Design doc `docs/design/deploy-config.md` §3 / §3.1.
- **Health check gains `<engine>[config]`**: if the run config read at engine startup differs from the current declaration (Control upgraded / profile changed, engine not restarted) -> PENDING + restart command.
- **Strata auto-update `local-llm serve engine-update [--apply] [--allow-major] [--json]`** (`serve/strataupdate.py`; pm2 cron app `local-llm-engine-update`,
  on friday daily at 04:20 / 16:20): minor versions upgrade automatically when the engine is idle -> contract health check -> roll back on failure; major versions / Strata changing the model files only DM the owner to ask. Design doc `docs/design/operations.md` §11.

What callers need to do: **agent-dev-harness must bump its pin to `v0.7.0`**: its memory budgeting reads the host's deploy config through the pinned `local_llm.serve.deploycfg` -
v0.6.0 does not understand the new key `strata` or the model `inkling-2-mini-sq20` => it cannot read it and reports "cannot determine resident memory"; after bumping it subtracts the profile peak of 25.0 GB (previously 49.5 GB).
Work-side client code that calls the local model needs no change (contract unchanged; callers that budget by token count should note the same material is 17-29% more tokens). **Gideon** needs no code change and may stay on its pin
(client unchanged; the capability table is read from the server). **Host**: fast-forward the checkout to `v0.7.0`, then with the clean env from `docs/design/operations.md` §1.1 run `pm2 delete` + `pm2 start …
--only local-llm-engine,local-llm-proxy,local-llm-engine-update && pm2 save` (done 2026-11-29, recorded in §12).

## 0.6.0

2026-11-07. Two client behaviors that let background batch work occupy the engine for nothing
(found on 2026-11-06 by investigating chat drafting on server through the caller's model-call ledger). Design doc `docs/design/client.md` §2 / §3 / §4 / §5.

- **New optional parameter `min_attempt_s` for `Client.chat` / `Client.run`**: the minimum number of seconds that must remain before each retry after a backoff, and before `run`'s correction round
  (`core.attempt_floor`; omitted / smaller = the library floor `core.MIN_ATTEMPT_S`, as before). If there is not enough time, nothing is started: the retry path returns the previous failure (preempted / queue timeout =
  `unavailable` + `retry_after_s`, TRANSIENT), the correction path returns `invalid_output` with the text blanked (previously, with less than the library floor left, the first-round text was kept; now it matches "still invalid after correction", pitfall card
  `client/run-blanks-the-text-on-invalid-output.md`: record the first-round text in `validate`). The first attempt, the capabilities backoff before it, and the attempt right after a 401 key swap
  ignore it (library floor only, as before).
  Not a positive finite number -> `ValueError`. Previously only the library floor applied: after a preemption, even with tens of seconds left, another thinking round (300 s or more) was started, cut by the total budget, and discarded.
  When no further attempt is started, the end of `detail` says how long it would have to wait, how long an attempt needs at minimum, and how much time is left (previously just "(must wait Ns, not enough budget)").
- **`Client.run`: no correction when the first round hits the output cap without writing a single character of answer**: check `core.empty_cut` (`finish_reason == "length"`, blank text,
  no tool calls; with thinking on, thinking consumed `max_tokens`). Returns `invalid_output` directly (`corrected=0`, empty `text`); the first problem in the list says the cap was hit (and that thinking consumed it when there is a thinking section;
  it no longer says "write shorter"), and `detail` starts with a note that the first round wrote no answer at all. `validate` is still called once with the (blank) first-round text. Previously a correction round was run anyway: an empty assistant turn,
  same thinking level and cap, so it was always truncated again, wasting a whole round. An empty answer that finished normally (`stop`) is still corrected.
- Two pitfall cards: `client/retry-without-a-rounds-time-left-wastes-the-engine.md`, `client/empty-answer-cut-at-the-cap-is-not-corrected.md`.

What callers need to do: **agent-dev-harness** bumps its pin to `v0.6.0`; its background batch calls with thinking on (chat drafting / document-ingestion drafting, passing `**kw` through unchanged)
should also pass `min_attempt_s` (≈ the slowest round) to actually stop starting wasted retries /
corrections - omitting it behaves as before. The "no correction for empty answers" rule takes effect on upgrade and matches the caller-side handling of "empty first answer = invalid, not archived": `validate` still records the blank first-round
text; only the wasted correction round is skipped. When there is not enough budget for a correction, `text` is now blanked: callers that archive the first round from what `validate` recorded are unaffected. **Gideon** may upgrade (nothing breaks if it does not; pass `min_attempt_s` for background / batch thinking calls). **Host**: client-only change, proxy / engine unchanged,
no redeploy and no restart needed.

## 0.5.1

2026-11-02. Interface unchanged (`loop.run` / `Outcome` / `TIERS` / `FAILURES` as before).

- **Finishing the device-tier Pi tool loop (7 items left from round 2 of the v0.5.0 dev-review)**, design doc `docs/design/pi-loop.md` §2 / §4:
  - On relay shutdown (`Relay.close`), first cut requests still waiting on upstream (closing the upstream connection: the proxy dequeues queued ones and has the engine cancel running ones on the spot; previously, after Pi was stopped by the wall clock / cancellation,
    they kept queueing and, once admitted, the engine still started generating), record them as Pi disconnects, then take the summary (`session.run_once` used to take the summary first, leaving the last request unrecorded).
    => when the wall clock expires with requests in flight (including one Pi is retrying automatically), it reports `deadline`; previously an earlier, already-past 503 made it report `model_unavailable`;
    when Pi is stuck in a retry backoff after a failure (no request in flight) it still reports `model_unavailable` (precedence in pi-loop.md §4).
  - The guard's verdict budget `guard.ANSWER_BUDGET_S` (shorter than the extension's timeout for waiting on a verdict): if no verdict in time -> the call is blocked / the result withheld, the ledger records `error = guard_timeout`,
    it is not counted in the totals, and the reservation is still settled (previously the extension had already withheld it on timeout while the ledger recorded success and counted it).
  - The extension's guard requests are wired to Pi's `ctx.signal` (cancelling the round cuts them immediately and resolves as "block / withhold"); the verdict timeout is now passed from Python via env (no separate number in the extension).
  - The guard token and the relay token are separate and not interchangeable; the guard token never goes into any env: it is handed to the extension through a mode-600 file in the workdir, which the extension deletes after reading, and it also removes the guard's env keys
    from `process.env` => bash subprocesses started by Pi cannot get it (locked by a real-Pi test). The relay token stays in Pi's env (Pi needs it for model requests) and cannot reach the guard endpoint.
  - The extension's fallback message was reworded to match the style of the guard's reasons.
  - Pi's temp directory is now private to the run (`tempfile.mkdtemp`, mode 700, deleted entirely afterwards; `runner.env_for(tmpdir=…)` points `TMPDIR` / `TMP` / `TEMP` at it):
    Pi writes the full text of oversized bash output there (untruncated, unredacted); `NODE_DISABLE_COMPILE_CACHE=1` (the node compile cache for Pi's entry point no longer writes to the shared temp dir; startup is a few tens of ms slower).
    Both apply to every `session.run_once` / `local-llm pi run`.
- **The list of names stripped at the pm2 boundary gains the dev harness's dispatch-session marker `HARNESS_AUTODEV_DISPATCH`**: `_internal/nodebin.py::SESSION_ENV_TOKENS` and
  the `filter_env` in `deploy/friday/ecosystem.config.js` (like `PM2_ONLY_EXACT`: stripped only at the pm2 boundary; this repo uses this list only at the pm2 boundary).

What callers need to do: **Gideon** may upgrade to `v0.5.1` (nothing breaks if it does not; after upgrading: `$TMPDIR` in device-tier bash is private to the run and deleted afterwards - write anything to keep into cwd;
the ledger may contain a new `guard_timeout`; `deadline` on wall-clock expiry is more accurate). **agent-dev-harness**, if pinned to v0.5.0, may upgrade to `v0.5.1` (it does not use the device tier; the `pi run` temp-dir / shutdown accounting
fixes and `serve pm2-env --unset-sh` also stripping the dispatch marker only make behavior more correct). **Host**: proxy / engine code unchanged, no restart of resident processes; after pulling
`v0.5.1`, each tick's `serve check --heal` also strips the dispatch marker when invoking pm2 (the command line runs fresh, no restart needed); the `filter_env` in `ecosystem.config.js` only takes effect on the next
`pm2 start <ecosystem>` (check what is frozen into the current resident processes with `bin/local-llm serve pm2-env`).

## 0.5.0

2026-11-01.

- **Device-tier Pi tool loop `local_llm.agent.pi.loop.run`**: replaces Gideon's own `qwen_tools.run_loop`. One call = one bounded Pi session
  (wall clock `deadline_s` + request count `max_requests`), plus three Python-side gates: a per-call tool allowlist (`loop.TIERS` = read / write / device;
  Pi's `--tools` opens only these), a cwd + add_dirs directory fence (reads only within cwd + add_dirs, writes only within cwd; paths are resolved with Pi's own rules, then judged by real path;
  `@/etc/hosts`, `~//…`, symlink escapes and lone surrogates are all blocked, `file://` is always rejected), and per-call / total output caps (truncation is stated; the total is reserved per call so a parallel batch is bounded too,
  and once the cap is reached no more tools run); optional `scrub=` redaction. Failure classes `loop.FAILURES` (`model_unavailable` / `pi_unavailable` / `rejected` / `cancelled` / `deadline` /
  `request_budget` / `pi_error` / `guard_unavailable` / `truncated` / `empty_answer` / `no_tool_success`); when `ok=False`, `text` is always empty.
  Design doc `docs/design/pi-loop.md`.
- Implementation: a new Pi extension `agent/pi/guard_ext.ts` (forward-only, every failure treated as "block"; shipped with the package, `pyproject.toml` gains package-data) sends every tool call / result
  to the local relay's guard endpoint; verdicts in `agent/pi/guard.py`. New optional parameters `Relay(guard=…)` / `session.run_once(guard=…)`; `Relay.summary()` gains `last`;
  `run_once` gains `relay_error` when it stops at starting the relay; `runner.EventStats.summary()` gains `tool_names` / `executed`, and `runner.run` also returns `final_text`.
- **Fixes in `session.run_once` / `local-llm pi run`** (benefit every Pi caller): (1) `ok` additionally requires the last assistant message's stopReason not to be
  `error` / `aborted` (in Pi 1.4.0 `--mode json`, a model error still exits 0 and used to be reported as done; `pi run` now returns rc 1 in this case); (2) `final_text` is the last message recorded in memory by the
  supervising process (previously read backwards from the event file, where each line is truncated to 20000 characters, so long answers fell back to the previous message); (3) when Pi fails to start, `why` includes its stderr. Pi's env also merges
  `NO_PROXY` / `no_proxy` and adds loopback, plus `JITI_FS_CACHE=false`; a prompt starting with `@` / `-` gets a leading space (Pi would otherwise read `@x` as a file into the first message).
- Two pitfall cards: `agent/pi-strips-at-prefix-before-resolving-paths.md`, `agent/pi-extension-handler-errors-fail-open.md`.

What callers need to do: **Gideon** bumps its pin to `v0.5.0` and replaces `qwen_tools.run_loop` per the mapping table in `docs/design/pi-loop.md` §5: read / write / device tiers ->
`loop.run`; search tier -> `local_llm.agent.websearch.run` (since v0.4.0); none tier -> `client.chat`; then deletes its own copy. Machines running Gideon need node
and the pinned Pi installed (`local-llm pi ensure`). Behavior differences from run_loop: bash has no job_wait; commands still running at `deadline_s` are killed (give check-in style flows enough time
or make them re-entrant); `Client(on_record=…)` is not called (see usage in `out.relay["totals"]`); `system_prompt_file` replaces Pi's whole system prompt.
**agent-dev-harness** need not bump its pin (it does not use the device tier; the `pi run` fixes only make failures more accurate). No host redeploy / restart (proxy / engine code unchanged).

## 0.4.0

2026-11-01.

- **Web search becomes a built-in capability of this library** (design decision: the capability lives in local_llm, the backend stays on the NAS's private SearXNG; design doc `docs/design/websearch.md`):
  - Server: the proxy gains `POST /v1/web_search` (only for callers with a `web_search` rule in the deploy config; never forwarded to the generation engine). Search gate `serve/websearch.py`:
    query checks (empty / too long / control characters / **anything that looks like a secret is rejected with 400 and never leaves the host**) -> `slots` concurrent searches service-wide, round-robin across callers -> rate limits (service-wide + per caller,
    per minute / per hour; over the limit -> 429 `rate_limited` + Retry-After) -> `ssh <alias> python3 -c <fixed script>` (query via stdin, never argv; POST
    `q=&format=json&safesearch=2`, no redirects, 2 MB cap, 30 s timeout, the whole process group reaped on shutdown) -> normalization (<= 8 results, 300-character snippets, URLs > 500 characters dropped entirely,
    failing engines passed through; no results + engine failures = 502 `search_inconclusive`; backend broken = 502 `search_failed`; neither is ever treated as "no results").
    The rules are carried over from Gideon's existing implementation; `safesearch=2` is new (measured: Bing mixed in adult sites).
  - New machine-readable reasons `rate_limited` / `search_failed` / `search_inconclusive` (`config.REASONS`); `/v1/capabilities` gains `web_search` (shape and limits when a backend is configured,
    `null` otherwise; `api_version` unchanged); `/healthz` gains `web_search` (gate counters and the last failure; never query terms); the usage log gets one line per search
    `model = web_search:<purpose>` (never query terms / results).
  - Deploy config: optional top-level `web_search` (`ssh` / `url` / `slots` / `per_min` / `per_hour`, all five required) + optional per-caller `web_search`
    (`max_pending` / `per_min` / `per_hour`). friday: backend `nas` (NAS at `127.0.0.1:18888`), enabled for both `work` and `gideon`.
  - Client: `Client.web_search(query, purpose=, budget_s=)` -> `WebSearchResult` (never raises); new failure classes `search_failed` / `search_inconclusive`
    (not retried); 429 / 503 back off per Retry-After.
  - For models: `local_llm.agent.websearch` - `run(...)` (tool loop + built-in `web_search` tool + rules in the system prompt + results marked untrusted +
    a check that "the answer cites a returned URL" + one bounded correction + a final step with tools disabled that may only answer) / `WebSearch` (tool only) / `judge` / `cited` / `render`.
  - CLI `local-llm web-search` (search once, without a model).
- Fixes beyond the carried-over rules (from measurements / adversarial review): `answers` accepts a list of objects (the NAS's SearXNG actually returns `{"answer", …}` objects; accepting only strings made
  every query with an instant answer fail - Gideon's existing version had the same hole); "cites a URL" extracts whole URLs before comparing (substring comparison would count `examplepay.com` as citing `examplepay.com.cn`);
  a tool loop that stops at a tool-call step (budget exhausted) is no longer judged as a "valid" empty answer; Retry-After uses the most restrictive rate window; 503s returned during shutdown do not consume quota;
  ssh's own errors are classified (host key / auth / resolution / connection refused …; the raw text only goes to the proxy log, never to the key-less `/healthz`);
  no more unbounded hangs when a descendant process holds the pipe; if the model still calls search in the "answer only" step, no search is actually run; `toolloop.answered(out)` (new) tells whether a tool loop ended with an answer.
- Query checks reject these (400, never leaves the host): empty / too long / invalid UTF-8 / control characters (C0 / C1, line separators, bidi controls) / looks like a secret (zero-width characters are stripped first).
  `failure` of `agent.websearch.run`: `invalid_output` (`why` = `uncited` / `not_searched` / `no_search_succeeded` / `max_steps`),
  `timeout` (budget exhausted before answering), or a client failure class; the client backs off and retries on 500 (the search gate's own error) like the generation path.
- New knowledge area `websearch` (`docs/pitfalls/websearch/`: Bing returns off-topic junk; do not compare citations by substring; answers are objects); the `agent` area gains
  `toolloop-stop-keeps-the-last-tool-step` (when the tool loop stops at max_steps / timeout, `out.result` is the ok result of the tool-call step - applies to other callers too).

What callers need to do:
- **agent-dev-harness**: bump the pin to `v0.4.0` to use web search; its document-ingestion public-docs lookup switches to `Client.web_search` (raw results only) or
  `local_llm.agent.websearch.run` (let Qwen search + answer + cite), labelling the source "public sources" + the URLs from `ans.cited` / `r.results`. Callers not using search need not upgrade.
- **Gideon**: upgrade to `v0.4.0` and replace its own `gateway/websearch.py` and `t_web_search` in `qwen_tools.py` per `docs/integration/gideon.md` §10.
- **Host (friday)**: after fast-forwarding the checkout to this release, `pm2 restart local-llm-proxy` (the search gate is built from the deploy config when the proxy starts; the engine is untouched). Until the restart,
  callers get `incompatible_server` (no `web_search` in the capabilities). Verify: `web_search` is not null in
  `bin/local-llm capabilities --config deploy/friday/serve.json --json`.

## 0.3.0

2026-11-01.

- **New: code sandbox tool `local_llm.agent.sandbox`**: lets the model write Python, run it in an isolated sandbox and get the result back (counting / sums / date differences / table statistics;
  Qwen's mental arithmetic is unreliable). `python_tool(inputs=…, limits=…)` builds a `toolloop.Tool` (tool name `run_python`, single parameter `code: string`),
  which callers add to `toolloop.run`'s `tools` per call; or call `run_python(code, inputs=…)` directly -> `Outcome` (`kind` / `result` / `stdout` / `error` / `denied` …).
  Two isolation layers: a deny-by-default `sandbox-exec` kernel profile (read-only Python install, system libraries, this run's `input/`; no network, subprocesses, `$HOME` or file writes) + an
  audit hook in the interpreter; limits: wall clock, CPU time, memory (phys_footprint watchdog + peak afterwards), stdout + stderr bytes; when exceeded the process is reaped and `kind` and the error message say which.
  macOS only (other platforms: `available()` says no; it never falls back to running unisolated). Design doc `docs/design/agent.md` §7.
- New commands `local-llm sandbox check [--json]` (local self-test: tries to break each wall once) and `local-llm sandbox run --code … [--input name=file …] [--json]`.
- Measured on friday 2026-11-01: four counting questions, 2/4 correct without the tool, 4/4 with it (agent.md §7.3).

What callers need to do: bump the pin to `v0.3.0` to use this tool (additions only; existing interfaces, failure classes and `api_version` unchanged; callers not using it need not upgrade).
On the Mac that will run the tool, run `local-llm sandbox check` once (rc 0 = all walls hold). Host: **no** engine / proxy restart (server code unchanged;
`server_version` in `/v1/capabilities` becomes 0.3.0 only after the next proxy restart).

## 0.2.1

2026-11-01.

- **Client timeout messages say which limit fired**: each wait = min(this phase's own limit, remaining total budget); when the remaining total budget is smaller, `detail` now starts with
  `core.BUDGET_SPENT` ("total budget spent"), says what it was still waiting for and how long the request has run (for streaming, also when the last chunk arrived), instead of "streaming: no new data for 60s" / "first-byte timeout" /
  "response-header timeout". Messages for genuine stalls are unchanged (the header-wait message now includes the number of seconds instead of just "timed out"). Logic in `core.timeout_detail` /
  `core.capped_by_budget`; the failure class is still `timeout` and retry behavior is unchanged. Trigger: two drafting rounds cut at 600 s, where the old message sent people investigating proxy buffering.
- **pm2 env no longer freezes Claude session variables**: every app's `filter_env` in `deploy/friday/ecosystem.config.js` includes the session family
  (`_internal/nodebin.py::SESSION_ENV_TOKENS`, mirroring the dev harness's `PM2_FILTER_TOKENS`); this repo's own pm2 invocations (per-tick self-healing / health check) strip the session family;
  new subcommand `local-llm serve pm2-env` (shows which session-family keys are frozen into the two apps, key names only; `--unset-sh` prints an eval snippet for running pm2 by hand).
  Variables already frozen in require a manual `pm2 delete` + `pm2 start` re-registration on the host (`docs/design/operations.md` §1.1).
- The knowledge-base read gate (areas / generated indexes) and test-infrastructure changes (already on main after 0.2.0) ship with this release.

What callers need to do: bump the pin to `v0.2.1` to get the new timeout messages (interfaces, failure classes and `api_version` unchanged; nothing breaks without it). Callers that detect "cut by the total budget" from the message
should check whether `detail` starts with `core.BUDGET_SPENT` (more robust: compare `duration_s` with the `budget_s` passed). Host: just fast-forward the checkout
(proxy / engine runtime code unchanged, it keeps serving without a restart; `server_version` in `/v1/capabilities` becomes 0.2.1 only after a proxy restart); to clear frozen session variables,
re-register both apps in a quiet window per operations.md §1.1 (the engine takes a few minutes to reload).

## 0.2.0

2026-10-25.

- **New generation priority `batch`**: `config.PRIORITIES` = interactive -> background -> batch. Batch queues behind background, and running batch (streaming) requests are preempted by interactive **or background**;
  starvation protection is now counted per "caller x priority" (background and batch each have a guaranteed minimum). Why: when agent sessions (background) shared a priority with batch summaries, a batch request held the slot for 40-60 s and the agent
  mostly hit queue timeouts on each turn until its retries ran out and the session ended. `priorities` / `queue_wait_max_s` in `/v1/capabilities` gain `batch`. Background / batch requests that get a slot first wait
  `BACKGROUND_SETTLE_S` before connecting to the engine. `/healthz` snapshot: in `starved` / `bg_waiting_s`, non-background priorities are written as `caller/priority`; `running[]` gains `stream` / `idle_s`.
- **New "engine slot stuck" criterion**: streaming requests are judged by "how long since bytes were last read from the engine" (`health.stall_alert_s(window)` = first-byte time for a full window + 60 s;
  with a hard cap `SLOT_HELD_HARD_S`); non-streaming still uses occupancy time `SLOT_HELD_ALERT_S`. The proxy records progress on every forwarded chunk (`Scheduler.note_progress`).
  Judging by duration alone, a legitimate agent request with close to 64K input + 8192 output would be reported as stuck.
- **Client**: every priority other than interactive is always sent streaming (`core.must_stream`; previously only the literal `background`). `local-llm ask --priority` accepts `batch`.
- **Pi**: the relay normalizes nullable tool parameter types (`["integer", "null"]`) to a single type (the engine's streaming tool parser crashes on array types; with the real engine,
  4/4 crashed as-is and it succeeded first time after normalization); new `agent.pi.session` (end-to-end, with thinking level chosen per task type `KIND_THINKING`) and the CLI `local-llm pi run`.

What callers need to do: batch throughput jobs (batch summaries, shadow replays) switch to `priority="batch"` (check `caps.priorities` first - the 0.1.0 server does not have it);
agent sessions stay at background. Deploy the 0.2.0 proxy on the host first (`pm2 restart local-llm-proxy`, engine untouched), then let callers send `batch`.

## 0.1.0

First release (2026-10-25): the local model service moved out of the dev harness into its own repo; the dev harness (work side) and Gideon (home side) are both just consumers.

- **Server** (`local-llm serve …`, host friday): authenticating forwarding proxy (identifies callers by key, source-IP allowlist, usage logs separated per caller),
  fair per-caller queueing + preemption + starvation protection, resident generation engine (model profile `qwen3.8-27b-8bit` / engine profile `vlm-dflash2`), on-demand embedding
  (`qwen3-embedding-0.6b`), health check `serve check`, pf allowlist rendering and self-check, probes / bench. Deploy config `deploy/friday/serve.json`.
- **New endpoint `GET /v1/capabilities`** (no key needed, still allowlisted): model facts (window, thinking fields and valid levels, vision, caveats) + protocol constants, `api_version: 1`.
- When the proxy rejects / cuts a request, the error body and the in-stream error event gain a machine-readable `reason` (`queue_full` / `queue_timeout` / `preempted` / `restarting` /
  `engine_down` / `engine_cut`); the 503 message for "engine unreachable" also carries the English retry marker.
- **Client** (standard library only, Python >= 3.12, tested on 3.13 / 3.14 / 3.15): `Client(base_url=, key=callback or a mode-600 file, caller=, route=, on_record=)`;
  `priority` required on every call; `thinking=None|a level the server accepts` (no level field sent when off); a random seed per attempt (or the pinned one);
  structured results + `stop_reason`; never raises; embedding; context budget / token estimate / trimming.
- **Tools**: a simple loop for Python function tools, `local_llm.agent.toolloop`; multi-step read/write / command execution goes through a pinned Pi (`local_llm.agent.pi`: install,
  config rendered from server capabilities, a local relay that holds the real key).
- Pitfalls and locks: `docs/pitfalls/` (39 entries, each with a lock). Machine-enforced dev discipline (not shipped with the package): `devtools/`, `githooks/`, `.claude/settings.json`.

What callers need to do: install by tag (`pip install "local-llm @ git+https://github.com/your-github/local-llm.git@v0.1.0"`); integration in
`docs/integration/gideon.md` (Gideon). Before friday switches to this repo's service, the old service has no `/v1/capabilities`,
so the client gets `incompatible_server`.
