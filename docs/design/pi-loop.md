# Device-profile Pi tool loop: `local_llm.agent.pi.loop` (allowlist / directory fence / output caps / failure classes)

> **Who reads this**: callers that let the local model read/write files and run commands **within a bounded scope** (Gideon's device profile); anyone changing the guard rules, the guard extension or the failure classification.
> **All rules live in code** (names relative to `src/local_llm/`): `agent/pi/loop.py` (entry point `run`, failure classification `classify`), `agent/pi/guard.py` (allowlist,
> path fence, truncation, reservations), `agent/pi/guard_ext.ts` (Pi extension, forwards only), the guard endpoint in `agent/pi/relay.py`, `agent/pi/session.py::run_once(guard=…)`.
> How Pi itself is installed / configured / relayed / supervised: [agent.md](agent.md) §4.

## 1. What it is

The Qwen tool loop that Gideon used to maintain itself (`qwen_tools.run_loop`) moved into this library: one call = one bounded Pi session (the pipeline in [agent.md](agent.md) §4.6),
plus three gates judged in Python -- a per-call tool allowlist, a cwd + add_dirs directory fence, per-result / total output caps -- and a clear set of failure classes (Gideon's five requirements:
pinned version, allowlist, directory sandbox, bounded output, explicit error when the model is unavailable).

```python
from local_llm.agent.pi import loop as PL
out = PL.run(client, prompt="Turn last week's to-dos in notes/ into a checklist in todo.md", tools=PL.TIERS["write"],
             cwd="/data/me", add_dirs=["/data/shared"], limits=PL.Limits(tool_output_chars=8000, total_output_chars=48000),
             priority="background", thinking="medium", deadline_s=600, max_requests=24, workdir="/state/gideon/run-1",
             scrub=my_scrub, require_tool_success=True)
out.ok, out.text, out.failure, out.why, out.calls      # when ok=False, text is always ""
```

Prerequisites: the machine running it has node and the pinned Pi installed (`local-llm pi ensure`); bad arguments (empty allowlist / unknown names, missing directory, bad `limits`) -> `ValueError`
with no request sent; everything else comes back as an `Outcome` and never raises.

## 2. How it intercepts

- Before Pi runs each tool (`tool_call`) / after each result comes back (`tool_result`), the guard extension `guard_ext.ts` POSTs it along with its `toolCallId` to the local relay's guard endpoint
  (`/tool_call` / `/tool_result` under `relay.GUARD_PATH`; guard requests don't count against the request budget and aren't logged by the relay), and the relay hands it to `guard.Guard`. Blocked = Pi gives the model
  an error result stating the reason and the tool does not run; results are truncated to the caps and `details` is cleared (it holds the untruncated / unscrubbed original, which would land in the event stream) before the model sees them.
- **The extension's env protocol exists only once, in Python** (`guard.py` header; keys `guard.URL_ENV` / `guard.TOKEN_FILE_ENV` / `guard.TIMEOUT_ENV`): the guard address,
  the verdict timeout (`guard.EXT_TIMEOUT_S`, no separate number in the extension), and the mode-600 file holding the guard token (`session.GUARD_TOKEN_FILE` in the workdir).
  The guard token (`Relay.guard_token`) and the relay token Pi uses for model requests are **two separate tokens**, not interchangeable, and neither goes into any env: on load the extension reads the file, deletes it immediately
  and deletes these keys from `process.env` -- Pi takes `process.env` fresh when it starts bash, so bash children get nothing (locked by a real-Pi test). The relay token is still in Pi's env
  (Pi needs it for model requests); bash getting it can only send model requests through the relay (still counted against `max_requests` and bound by `deadline_s`) and can't reach the guard endpoint.
- **Failure direction is always "closed"**: if the extension can't get a verdict (can't connect / non-200 / unrecognized verdict / timeout / missing config) -> block the call, withhold the result; if the guard itself throws -> the relay returns an explicit 500.
  When Pi cancels the turn (`ctx.signal`) the guard request is cut immediately and likewise ends as "block / withhold". The fallback message uses the same wording style as the guard's own reasons.
  A throwing `tool_result` handler in Pi passes the original result through, so the extension catches its own errors (pitfall card `docs/pitfalls/agent/pi-extension-handler-errors-fail-open.md`).
- **Verdict budget** (`guard.ANSWER_BUDGET_S`, clearly shorter than the extension's timeout): if the guard hasn't decided within this time from receiving the request from the relay (slow caller `scrub`, a path on a hung mount)
  -> it also records "block / withhold" (`guard_timeout`) and answers that way, so the ledger and totals match what the model saw (never: the extension withheld on timeout but the ledger recorded success).
  Known limit: for the one request the extension cuts when Pi cancels the turn, the guard may already have recorded an allow -- the turn ends as `cancelled` / `deadline` with empty `text` anyway.
- Guard skipped -> `guard_unavailable` (`loop._guard_missed`): allowlisted calls that Pi **actually executed** (`tool_execution_end` with `durationMs`,
  `runner.EventStats.executed`) are reconciled by toolCallId; each one must have been both asked about (allowed) and had its result submitted (settled). Calls that failed argument validation / are in truncated messages
  also emit `tool_execution_start` in Pi but never call the hooks -- those don't count (never count by start: one bad-argument call from the model would report a healthy turn as a broken guard).
  If the extension file itself fails to load, Pi 1.4.0 exits 1 immediately -> `pi_error` (`why` carries Pi's stderr).
- Pi's env gets some extra hardening (`runner.env_for`): `NO_PROXY` adds loopback (otherwise with HTTP(S)_PROXY set, requests to the relay and their token detour through the proxy),
  `JITI_FS_CACHE=false` (the extension is transpiled fresh each time, never from a world-writable transpile cache in tmpdir), `NODE_DISABLE_COMPILE_CACHE=1` (Pi's node compile cache
  writes to `os.tmpdir()` by default; disabling it makes Pi start a few tens of ms slower, measured locally 2026-11-02), `TMPDIR` / `TMP` / `TEMP` point to a private temp dir for this turn
  (`tempfile.mkdtemp`, 700, deleted entirely afterwards; Pi writes the **full** (untruncated, unscrubbed) text of long bash output there, which must not stay somewhere shared after the run).
  A prompt starting with `@` / `-` gets a leading space (`runner.safe_prompt`: Pi treats an `@x` positional argument as reading a file into the first message, bypassing every hook).

## 3. The three gates

- **Allowlist** `tools` is required and must be non-empty: `TIERS` = `read` (read / ls / grep / find) / `write` (adds write / edit) / `device` (adds bash).
  Pi's `--tools` enables only these (tools outside the allowlist are never registered in Pi), and the guard checks again.
- **Directory fence**: read tools only inside cwd + add_dirs, write tools only inside cwd; paths are resolved by Pi's own rules (strip one leading `@`, Unicode spaces, `~` / `~/`
  joined like node `path.join`) and judged on the real path; `read` finds the first existing variant in Pi's order before judging (`guard.pi_read_target`). `file://` is always rejected
  (Pi parses it with WHATWG rules; an incomplete replica would leave holes); `~` paths are rejected when `HOME` is an empty string. Non-object arguments, read / write / edit without a path, a path with NUL or
  lone surrogates (U+D800–DFFF: Python encodes them as raw bytes via surrogateescape, node as U+FFFD, so the two would open different files) -> blocked as bad input.
  Pitfall card `docs/pitfalls/agent/pi-strips-at-prefix-before-resolving-paths.md`.
  Note: **bash is not fenced by path** (same as Gideon's existing device profile: what a command can touch depends on the command) -- only granted in the `device` tier.
- **Output caps** `limits` (both positive integers, total >= per-result, required): each result is truncated to `tool_output_chars` (bash keeps the tail, others keep the head); once the turn's total reaches
  `total_output_chars` no more tools run. The total uses **reservations**: verdicts for a parallel batch of Pi calls all come before any result returns, so each allow reserves
  `min(per-result cap, remaining)` (queued by toolCallId; empty / duplicate ids are first-come first-settled too); when used + reserved fills the remainder, the call is blocked before it runs -- if it's really used up the block kind is
  `total_output_limit` (the model should answer from what it has), if it's only filled by reservations in the same batch it's `total_output_reserved` (the model should wait for results before calling again). When a result settles it returns at most
  `min(per-result cap, its reservation + currently free)`; truncated results state the original length / how much was kept / which cap applied ("no more tools will run" is written only when the total is used up).
  Images don't count towards characters and are omitted once the total is reached. The final answer is governed by `config.MAX_TOKENS` (hitting the cap = `truncated`).
- **Scrubbing** `scrub=` (optional, a caller function): each result's text goes through it before truncation; if it throws -> that result is withheld (verdict carries `isError`, ledger records `scrub_failed`).

## 4. Bounds, failure classes, ledger

- `deadline_s` (reaps the whole Pi process group when it expires) and `max_requests` (request count, **including** Pi's automatic retries after preemption / errors; be generous) are required; the `priority` is required.
- Note: Pi 1.4.0 in `--mode json` exits 0 and finishes normally even when the model errors / the answer is truncated: "did it succeed" is read from the last assistant message's stopReason
  (`session.FAILED_STOPS`; `run_once`'s `ok` already uses it), and the final answer is the one the supervisor recorded in memory (`runner.EventStats.final_text`).
- Failure classes (`loop.FAILURES`, rule `loop.classify`; `why` is one plain sentence with no key). Order: when Pi did not succeed: cancel -> upstream rejected (4xx) -> upstream unavailable
  -> wall clock -> request count -> other; when Pi succeeded: guard skipped -> truncated -> empty answer -> no tool used. "Last upstream request" = the last one the relay recorded when closing: closing first cuts
  requests still waiting on upstream (closes the upstream connection, so the proxy dequeues queued ones and makes the engine cancel running ones on the spot) and records them as Pi disconnected (`relay.CLIENT_CLOSED`, not an upstream failure), then takes the summary.
  So when the wall clock expires **with a request in flight** (including a Pi auto-retry) -> `deadline`; when Pi is sitting in post-failure retry backoff (nothing in flight) -> the last request is that failure
  -> `model_unavailable` (design decision: the service-unavailable signal takes precedence):

| failure | When |
|---|---|
| `pi_unavailable` | Pi can't be installed (no node / npm failed) |
| `model_unavailable` | Can't reach the proxy / can't get server capabilities (Pi not started); or the relay's last upstream request was 401 / 403 / 408 / 429 / 5xx, a 200 carrying an in-stream error, or cut before the end marker (engine down / restarting / queue timeout / preempted until retries ran out / no key) |
| `rejected` | The server doesn't accept the thinking level or priority; or upstream rejected the request as bad (4xx other than 401 / 403 / 408 / 429) -- including the engine's "… context preserved." = one round of tool results blew the context (pitfall card `docs/pitfalls/agent/context-preserved-400-is-a-context-budget-problem.md`); retrying will fail again: lower `limits` or split the work |
| `cancelled` | Cancelled by the caller (judged before everything else) |
| `deadline` | Wall clock expired (the supervisor reaped Pi, or the relay refused on wall clock) |
| `request_budget` | Request count used up (the relay refused on request count) |
| `pi_error` | Pi itself errored or didn't finish; workdir not writable |
| `guard_unavailable` | Guard skipped (see §2) |
| `truncated` | The last answer hit the output cap and was truncated |
| `empty_answer` | Pi finished normally but the last answer is empty |
| `no_tool_success` | `require_tool_success=True`, but it answered without a single successful tool use |

- Ledger `out.calls`: one row per block `{name, id, ok: false, error: <block kind>}`, one row per result `{name, id, ok, error, chars, kept, cut}` (`id` = toolCallId,
  `cut` = `tool` / `total` / empty; scrub failure `error = scrub_failed`; guard didn't decide within the verdict budget `error = guard_timeout`, used on both the call and the result);
  never contains arguments or result text. `out.used_chars` = total characters returned to the model; `out.relay["last"]` = `{status, error}` of the last upstream request
  (with `refused` added if it was refused by a budget).

## 5. Mapping from Gideon's existing `run_loop` (migrate by following this; Gideon deletes its own copy)

| Gideon `qwen_tools` | Here |
|---|---|
| `task.tools` = read / write / device | `tools=PL.TIERS[task.tools]` |
| search tier (`web_search`) | `local_llm.agent.websearch.run` (since v0.4.0; not via Pi; mapping in the web_search section of [../integration/gideon.md](../integration/gideon.md)) |
| none tier | plain `client.chat` |
| `read_file` / `list_dir` / `grep` | Pi's read / ls / grep (plus find) |
| `write_file` (cwd only) | Pi's write / edit (cwd only) |
| `bash` + `job_wait` (not killed on timeout, returns a job id) | Pi's bash: waits for the command to finish (the model may pass `timeout`; Pi reaps that command when it expires). Note: no job_wait; at `deadline_s` the command **is killed** (next item); `$TMPDIR` inside commands is private to this turn and deleted afterwards (since v0.5.1, §2) |
| `MAX_OUT` 8000 (truncation not marked) | `Limits.tool_output_chars` (truncation marked) + the new total cap `total_output_chars` |
| `MAX_STEPS` 16 / `task.timeout_sec` | `max_requests` (includes auto retries) / `deadline_s` |
| `effort="medium"` | `thinking="medium"` |
| tool output through `scrub` | `scrub=scrub` |
| `capcatalog.inject` into messages | put it into the `prompt` text; note: `system_prompt_file` **replaces** Pi's own system prompt entirely (tool usage instructions included), so don't use it for the catalog |
| answered without a successful tool use -> `invalid_output` | `require_tool_success=True` -> `no_tool_success` |
| `LLMRateLimited` -> `rate_limited`; other exceptions -> `failed` | look at `out.failure` (§4); full queue / engine restart / unreachable all map to `model_unavailable` |
| one `llm.chat` per step (usage reported via Gideon's callback) | requests go through the local relay; `Client(on_record=…)` is **not** called; usage is in `out.relay["totals"]` (request count / tokens) and in the proxy's per-caller logs |

- Note: **an expired wall clock kills commands still running** (measured 2026-11-01 locally with real Pi: `deadline_s=4`, bash `sleep 12; touch x` -> when Pi got TERM it reaped the command
  it started, and `x` was never created). Gideon's existing "don't kill on timeout, return a job id" exists precisely so check-in style flows aren't killed halfway and duplicated on rerun: after migrating, such commands either
  get a generous `deadline_s` or are made re-entrant themselves (check before acting).

## 6. Measurements (2026-11-01, friday, Qwen3.8-27B-8bit, background priority, thinking off)

Real Pi + real model, `device` tier, `Limits(2000, 8000)`: one prompt asked the model to read a large file in cwd, read a file outside the fence, and write a file with bash, in that order. 4 requests, 0 errors:
the 8070-character file was truncated to 2000 and marked; the out-of-fence read was blocked and the model itself said in its answer it "couldn't read it (path outside the fence)"; bash wrote the file inside cwd; `ok=True`, correct answer.
The tests also have three locks using real local Pi + a fake engine (`tests/test_pi_loop.py::test_real_pi_*`; skipped on machines without Pi; the extension's "closed" behavior has separate static locks that don't need Pi),
and one extension behavior lock where node loads the bundled `.ts` directly (token file, `ctx.signal`, timeout from env only, fallback message; skipped when node has no built-in TS type stripping).
