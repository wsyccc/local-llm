# Agent design doc: letting the model "use tools" -- simple tool loop vs Pi (`local_llm.agent`)

> **Who reads this**: anyone letting the local model call tools (Python functions in their own process, or multi-step work that reads/writes files / runs commands); anyone changing Pi's pinned version, config or relay.
> **All rules live in code** (names relative to `src/local_llm/`): `agent/toolloop.py` (tool loop), `agent/sandbox.py` + `agent/sandbox_child.py` (code sandbox, §7),
> `agent/pi/install.py` (pinned install), `agent/pi/config.py`
> (config rendering), `agent/pi/relay.py` (local relay), `agent/pi/runner.py` (command line / env / supervision), `agent/pi/session.py` (end-to-end pipeline + thinking level
> by task type; CLI `local-llm pi run`, §4.6), `agent/pi/loop.py` + `agent/pi/guard.py` + `agent/pi/guard_ext.ts` (device-profile tool loop: allowlist /
> directory fence / output caps, §4.7 -> [pi-loop.md](pi-loop.md)). Client contract: [client.md](client.md).
> Origin: the generic Pi / relay parts of a sibling dev harness's local-agent evaluation (experiments E0–E4) and its Pi + local Qwen code-review QA design.
> Raw data and reproduction scripts live on the NAS; the harness-specific code-review QA orchestration (its tools, cloud-model test writing / judging) stayed in that harness.

## 1. Which path to choose (Gideon requirement 3)

| You want | Use | Why |
|---|---|---|
| The model calls **a few Python functions defined in your process** (weather, calendar, a quick count) and finishes in a few steps | `agent.toolloop.run` (§2) | Only goes through the proxy, no subprocess, no node; tools run synchronously in your process |
| The model **searches the web before answering** (facts / latest info, answer cites source URLs) | `agent.websearch.run` (tool loop + built-in `web_search` tool + check that "the answer cites returned URLs"; [websearch.md](websearch.md) §6) | One implementation, one set of rules; the backend is a private SearXNG on the NAS, called via the proxy |
| The model **reads/writes files / runs shell / long sessions** on its own (edit code, investigate, follow steps) | Pi (§3–§4): a pinned local agent client with built-in read / bash / edit / write, extensible with .ts extensions | Session compaction, tool execution and retries are already done by a mature client; don't hand-roll one in the tool loop |
| Same, but each run must **restrict** what the model can touch (read-only / writable / can run commands tiers, cwd + add_dirs fence, output caps, distinct failures) | `agent.pi.loop.run` (§4.7, [pi-loop.md](pi-loop.md)) | Pi does the work; this package's guard extension hands every tool call / result to Python for a verdict |
| The model must count / sum / compute date differences / tabulate **exactly** | `agent.sandbox.python_tool` (built-in tool for the tool loop; §7) | The model writes Python, an isolated sandbox runs it and returns the result; no node, only macOS's built-in sandbox-exec |

- Pi was chosen after the measurements (2026-10-22): first-round input 1.9K tokens, cold first token ≈5s, 3–5x faster than other clients on short tasks (§3).
- Both paths send requests through the proxy with an explicit caller-given priority; agent sessions use the **background priority**, bulk throughput work uses the **batch priority** (background preempts batch, so each agent round goes before batch;
  interactive requests don't preempt each other, so one long prefill would block real interactive requests up to the queue cap,
  [serve.md](serve.md) §4.1).

## 2. Simple tool loop: `agent.toolloop`

```python
from local_llm.agent.toolloop import Tool, run

def get_weather(city: str) -> str:
    return "Sunny 12°C"

tools = [Tool("get_weather", "Get the weather for a city",
              {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}, get_weather)]
out = run(client, [{"role": "user", "content": "Is it cold in Beijing today?"}], tools, purpose="me.weather", max_tokens=800,
          budget_s=120, priority="interactive", max_steps=4)
out.result.text, out.stop_reason, out.steps, out.calls, out.messages
```

- Each step = one `client.chat(..., tools=…)`; if the answer has `tool_calls` -> call each function (arguments parsed as JSON), append the results as `role: tool` messages and ask again;
  no `tool_calls` -> done, with that step's `stop_reason` ([client.md](client.md) §3).
- **Bounded**: `max_steps` is required (no fallback); still calling tools when it's reached -> `stop_reason = "max_steps"` (`toolloop.STOP_MAX_STEPS`); all steps share one `budget_s`,
  and when what's left can't fit an attempt -> `stop_reason = "timeout"`. Note: for these two stops `out.result` is the result of the **last step** (the tool-calling one): `ok=True` with mostly empty text --
  use `toolloop.answered(out)` to tell whether an answer was obtained (pitfall card `docs/pitfalls/agent/toolloop-stop-keeps-the-last-tool-step.md`).
- A tool raises / arguments can't be parsed / the model calls a nonexistent tool -> an **error description** is appended as the tool result so the model can fix it (exceptions never escape the loop and are never silently swallowed); `out.calls` records each call
  as `{name, ok, error, chars}` (no arguments / result text). Tool results are truncated to `toolloop.TOOL_RESULT_MAX_CHARS`.
- `out.messages` is the whole conversation (including tool results); reuse it to continue.
- Tool parameter schemas use only string / integer / boolean; never union types (§6 item 1: background calls always stream, and streaming tool parsing crashes on union types).
  `run` checks before starting the loop (`toolloop.union_type_paths`: parameters whose `type` is an array, including array items / inside anyOf) -> `ValueError` naming the tool and parameter,
  with no request sent; for optional parameters use a single type and leave them out of `required`.

## 3. Choosing Pi: measurement summary (2026-10-22, friday, Qwen3.8-27B-8bit + DFlash 2)

### 3.1 Client acceptance (E1; same snapshot, same 676-byte rules, thinking off, background priority; one run per cell)

T1 change a script + write own tests + run verification; T2 read-only investigation; T3 fix a planted bug; T4 short tool question; T5 vision (read code from a screenshot -> edit a file -> run a check). ✓ accepted, △ correct output but didn't finish, ✗ failed.

| Client (config) | Passed | T4 | T2 | T5 | T3 | T1 | First-round input | Cold first token | Issues |
|---|---|---|---|---|---|---|---|---|---|
| Pi 1.4.0 (read/bash/edit/write; `-ne --no-mcp -ns -np --offline`) | 4/5 | ✓ 8s | ✓ 37s | ✓ 47s | ✓ 102s | ✗ 869s | 1.9–2.0K | 4.6–5.9s | No retry after preemption (fixed, §4.3); T1 looped after writing over-strict tests |
| Codex 0.163 direct to `/v1/responses` | 3/5 | ✓ 25s | ✓ 62s | ✓ 84s | ✗ timeout | △ 528s | 7.0–7.1K | 17–20s | The engine's `/v1/responses` drops custom tools => no apply_patch |
| Codex 0.163 + LiteLLM 1.106.2 (Responses->Chat bridge) | 5/5 | ✓ 21s | ✓ 54s | ✓ 75s | ✓ 296s | ✓ 414s | 7.4–7.5K | 17–18s | None; but heavy input, slow |
| Qwen Code 0.26.0 | 2/5 | ✓ 41s | ✗ | ✓ 119s | ✗ | ✗ | 12.0–12.1K | 32–35s | Engine streaming tool parser crashes on union-type parameters |

- Selected: **Pi (primary)**, Codex via LiteLLM (secondary: most stable with thinking off, apply_patch works; not integrated in this library). Qwen Code out (needs engine-bug workarounds, 11–12K token first round).
- OpenCode 1.19.4 spot check (E4): 3/4 passed, 1.7–3.5x slower than Pi; each session fires a **concurrent** title request (1 engine slot => the main request queues behind it,
  half the sessions got 503 on the first main request); reading two whole files in parallel at 32K returned a non-retryable 400 `Protected conversation leaves no room for a summary`
  => stay with Pi.
- Without compaction, both Pi and Codex keep "system prompt / tool definitions byte-identical, history append-only" => the prefix cache hits all the way, first token 0.7–5s from round 2 on.

### 3.2 Thinking level × task type (E2; seconds = total including failed retries, tool round trips, compaction; one run per cell, directional only)

| Task type | Pi off | Pi low | Pi medium | Pi xhigh | Recommended |
|---|---|---|---|---|---|
| Short Q&A / extraction (T4) | ✓ 8 | ✓ 13 | — | — | **off** |
| Short tool task after a screenshot (T5) | ✓ 47 | ✓ 98 | — | — | **off** |
| Small code change + own tests (T1) | ✗ 869 | ✓ 268 | ✓ 207 | — | **medium** |
| Small bug fix (T3) | ✓ 102 | ✓ 284 | ✓ 209 | — | **medium** |
| Investigation (T2, read-only) | ✓ 37 | — | ✓ 62 | ✓ 73 | **medium** (escalate to xhigh manually if needed) |

- Code changes with off are unstable (looping); **medium is faster than low** (low's instruction actually makes it think longer: generated tokens on three small tasks off / low / medium / xhigh ≈ 4 / 384 / 181 / 202);
  levels are not hard budgets. Don't use low; high / minimal make the engine return 500 (the valid levels are whatever the server capability `thinking.efforts` says).
- Cold first token doesn't change with the level (a level only adds a 20–30-token instruction); the time all goes to decoding (thinking tokens at 17–29 tok/s).
- Never switch between off / medium and low / xhigh mid-session: the level instruction sits at the very start of the system section, so switching = the whole prefix is invalidated and recomputed (13.8K takes 34s);
  off <-> medium differ only in a few generation-prompt tokens. The relay therefore **pins one level for the whole session** (`relay.THINKING_OFF` + the levels the server accepts).

### 3.3 Cost of compaction (E2, with a 32K window)

| Who | Context at trigger | Compaction request | First round after compaction (cold) | Total |
|---|---|---|---|---|
| Pi (`reserveTokens` 8192 => triggers at about 24.5K) | 24.6–26.0K | Sends only the part to summarize, 1.4–3.7K tokens, 31–54s | 4.0K, 17s | ≈ 45–70s |
| Codex + LiteLLM | 24.2–26.1K | Full cold recompute 64–70s + decode, 76–174s | 7.6–8.7K, 22–31s | ≈ 100–200s |
| Qwen Code (rejected) | 27.7–27.9K | 20.7–21.7K cold compute + summary output, 249–266s | 16.9–18.0K, 43–46s | ≈ 300s |

Don't lower the compaction threshold (measured: triggering at 6.8K => repeated compaction, 20-minute timeout). After the window became 64K the threshold is recomputed as "window − output cap − margin" (§4.2); not separately measured at 64K.

## 4. How Pi is integrated (this library only **installs, configures and supervises**; the agent loop itself is Pi's)

### 4.1 Pinned install: `agent/pi/install.py`

- Package `install.PI_PACKAGE` @ `install.PI_VERSION`, installed into a user-level directory `install.pi_home()` (overridable via env `install.HOME_ENV` = `LOCAL_LLM_PI_HOME`, or explicit `home=`);
  never a global install, never touches PATH. CLI: `local-llm pi ensure` (or `--home DIR`) -> JSON `{ok, cli, node, home, version, installed_now, why, cancelled}`, rc 0 / 3.
- "Usable" = right version **and** `node cli --version` actually prints that version (a half-finished install can have package.json but not start); not usable -> clean up the leftovers and `npm install --prefix` **self-heals once**
  (bounded by `install.INSTALL_TIMEOUT_S`; concurrent installs queue on flock, lock wait capped by `install.LOCK_WAIT_S`). Install fails = npm's error returned as-is (never silently switch to another client / cloud model).
- Cancel: `cancel` is checked while waiting for the lock, before starting npm and while npm runs (npm goes through `_internal/proctree.run`; setting it reaps npm's whole process tree).
- Prerequisite: node on the host (PATH / `~/.local/bin` / nvm, `_internal/nodebin.find`; highest version wins).

### 4.2 Config rendering: `agent/pi/config.py` (written into this run's `PI_CODING_AGENT_DIR`)

- `models.json`: provider `config.PROVIDER` = the local relay (`baseUrl` = relay address, `apiKey: "$<token env name>"` -- a one-time token; the real key never enters any Pi file);
  `api: openai-completions`, `compat.thinkingFormat: "qwen"` (thinking fields at the top level); `contextWindow` / vision support / thinking-level mapping **all come from server capabilities**
  (`thinking_level_map`: levels the server accepts pass through, others map to None); output cap `config.MAX_TOKENS` (the engine's server-side fallback is 2048, not enough with thinking on).
- `settings.json`: auto-retry (why the count is raised to 10, see §4.3), compaction threshold (`reserveTokens` = "output cap + margin", i.e. triggers at window − output cap − margin),
  telemetry / update checks off. The actual numbers live only in `config.config_files`.

### 4.3 Local relay: `agent/pi/relay.py` (Pi <-> proxy)

- **The key never leaves the Python process**: Pi gets a one-time token for this run (the relay listens on 127.0.0.1 only and accepts only that token); the relay swaps in the caller's key in memory
  (`Client.key_fn`) and forwards to the proxy, so the real key can't appear in Pi's session files / event stream / logs. Upstream 401 -> swap the key once (`force=True`) and resend;
  no key from the caller's callback / 600 file -> a 401 to Pi (`authentication_error`, no key in the reason), never a crashed handler thread / "connection reset" (Pi would retry that as network jitter).
- **Priority and thinking level are pinned** (`relay.rewrite_body`): every request gets the caller-given priority (`priority` is required, no fallback); thinking fields are written to the top-level field the engine actually reads, at this run's level
  (with thinking off, **no** effort field), fields the engine ignores are removed; `max_tokens` is capped; a random seed is added if none was sent. `start()` checks that the priority / thinking level are accepted by the server.
- **Nullable tool parameter types are normalized to a single type** (`relay.single_type_tools` / `single_type_schema`): `type: ["integer", "null"]`
  -> `"integer"` (recursing into properties / items / anyOf …); unions of two or more non-null types can't be reduced and are forwarded as-is, with a `schema_unions` count in the log.
  Why: the engine crash in §6 item 1. Measured 2026-10-25 on friday (real engine, streaming, background priority, same request): sent as-is, all 4 attempts failed with
  `unhashable type: 'list'`; normalized, it succeeded first time with the correct tool call.
- **Bounded**: `begin_case(case_id, max_requests=…, deadline=…)` gives each case a request-count / wall-clock budget; exceeding it returns 400 (Pi treats it as non-retryable -> finishes).
  No numbers in the refusal text: Pi judges retryability by message text, and numbers could match its 429 / 503 regexes (`relay.budget_verdict`).
- **Accounting without content**: one row per request in `log_path` (time / case / priority / status / duration / tokens / finish_reason / tool names requested in this round); no prompts, screenshots, answers or keys.
  `relay.summary()` gives totals and per-case counts; `last` = `{status, error}` of the last request (with `refused` added if refused by a budget, values `relay.REFUSE_*`).
- **Guard endpoint** (only with `Relay(guard=…)`; used by the device-profile tool loop, [pi-loop.md](pi-loop.md) §2): `/tool_call` / `/tool_result` under `relay.GUARD_PATH`.
  Accepts only `Relay.guard_token` (separate from the `Relay.token` given to Pi, not interchangeable); passes the request's arrival time to the guard for its "verdict budget".
- **Close** (`close()`): cut requests still waiting on upstream (closing their upstream connections makes the proxy dequeue / cancel them instead of wasting engine time later),
  send nothing new, wait at most `relay.CLOSE_DRAIN_S` for them to be recorded (`error` = `relay.CLIENT_CLOSED` + `relay.RELAY_CLOSED`, not an upstream failure)
  => `summary()` is complete only after `close()` (the order `session.run_once` uses).
- **Pass-through**: non-200 upstream responses (429 / 503 / in-stream error) are forwarded to Pi as-is; the proxy's error messages already carry English markers ([serve.md](serve.md) §4.3). Upstream unreachable -> 503 + English marker;
  stream cut before the end marker -> append an in-stream error event with an English marker (`relay._emit_retryable`) -- without it the Pi session just dies. "Did it finish" uses the same rule as the proxy
  (`relay.stream_finished` -> `_internal/sse.py`: compares **whole lines** against the end markers / the last event is an error; substring matching would treat a cut stream whose text mentions `[DONE]` as finished).
  Stream reads give up after `relay.READ_IDLE_S` (socket grabbed at connect time: with `connection: close`, `conn.sock` is None after getresponse).
  Pi disconnects -> the relay closes upstream and the proxy cancels the engine work (background calls must stream to be preemptible).
- **How it reaches the proxy**: same rule as `Client` (`Client.route` + `reach.endpoint`); the route is decided once when the relay starts, and forwarding stays up while the relay lives.
- Why Pi retries 10 times (E2): before the fix Pi died on the first preemption (it judges retryability by message text; the proxy's messages were Chinese-only then);
  with English markers it retried, but 6 retries backed off ~3 minutes in total, less than the proxy's starvation guard (`config.BG_STARVATION_S`) => raised to 10.

### 4.4 Running one: `agent/pi/runner.py`

- Isolation: `--no-session` + no auto-discovery of extensions / skills / prompts / context files / agents (`-ne -ns -np -nc -na`) + `--no-mcp` + `--offline`:
  this run only takes what the caller explicitly gives (extensions `-e`, tool allowlist `--tools`, system prompt file).
- Tools: `tools=None` = Pi's built-in set (read / bash / edit / write …); a list = only those. An empty list is not allowed (Pi treats "empty" as "all");
  to get only an extension's tools, list just the extension's tool names (so the model can't change the acceptance check or touch the file system).
- env: strip `ANTHROPIC_*` / `OPENAI_*` / `CLAUDE_CODE_*` / `CLAUDE_CONFIG_DIR` (local relay only, nothing leaks to cloud models); `PI_CODING_AGENT_DIR` = this run's config dir;
  telemetry / version checks off; `NO_PROXY` / `no_proxy` merged plus loopback (else relay requests and their token detour via HTTP(S)_PROXY); `JITI_FS_CACHE=false`;
  `NODE_DISABLE_COMPILE_CACHE=1` (else Pi's compile cache goes to the shared `os.tmpdir()`); `tmpdir=` points `TMPDIR` / `TMP` / `TEMP` there
  (`runner.TMPDIR_KEYS`; omitted = untouched).
- A prompt starting with `@` / `-` gets a leading space (`runner.safe_prompt`): Pi treats an `@x` positional argument as "read file x into the first message" (bypassing every tool hook) and `-x` as an option.
- Shutdown (whichever comes first): Pi finishes itself / the caller says stop (`should_stop`, with `runner.STOP_GRACE_S` for it to exit on its own) / wall clock `deadline` / external cancel `cancel`.
  Reaping = TERM -> KILL of the whole process group (`_internal/proctree.killtree`; no child Pi started is left behind; never kill by process name). `cancel` set **before** Pi starts -> it isn't started.
- Event stream `--mode json` is written line by line to `events_path` (minus streaming deltas `runner.NOISY_EVENTS`, each line truncated to 20000 characters); `EventStats` summarizes rounds, tool calls (`tool_names`,
  actually executed `executed`), auto retries, compaction, errors, usage, and keeps the last assistant message's text / stopReason in memory (`final_text` / `last_stop`; `run` returns `final_text`).

### 4.5 Putting it together

```python
import threading, time
from local_llm.client import Client, KeyFile
from local_llm.agent.pi import config as PC, install as PI, relay as RL, runner as RN

pi = PI.ensure()                                          # self-heals with one install if missing; callers may inject node= / runner= (for the npm step;
                                                          # callers with their own process-tree reaping use their own; returns a same-shaped dict)
assert pi["ok"], pi["why"]
c = Client(base_url="http://10.0.0.9:18080/v1", key=KeyFile("~/.config/me/llm.key"), caller="me")
relay = RL.Relay(c, thinking="medium", priority="background", log_path="/tmp/run/relay.jsonl").start()
try:
    PC.write_config("/tmp/run/pi", relay_base_url=relay.base_url, token_env="LOCAL_LLM_RELAY_TOKEN", caps=relay.caps)
    cmd = RN.argv(node=pi["node"], cli=pi["cli"], model_id=relay.caps.model_id, thinking="medium",
                  prompt="Fix the failing test in tests/test_x.py, only change src/x.py")
    env = RN.env_for(agent_dir="/tmp/run/pi", node=pi["node"], token_env="LOCAL_LLM_RELAY_TOKEN", token=relay.token)
    deadline = time.time() + 900
    relay.begin_case("case-1", max_requests=60, deadline=deadline)
    res = RN.run(cmd, env=env, cwd="/path/to/workdir", events_path="/tmp/run/pi-events.jsonl", deadline=deadline,
                 should_stop=lambda: False, cancel=threading.Event())
finally:
    relay.close()                                         # close first (cuts and records in-flight requests), then take the summary
res["rc"], res["why_killed"], res["stats"], relay.summary()
```

- `thinking` gets the same value in both places (the relay pins requests; `--thinking` keeps Pi's prompt consistent); values = `relay.levels(caps.thinking_efforts)` (`off` + the levels the server accepts).
- Debugging: preemption = 503 rows in the relay log + `auto_retry_*` in Pi's event stream; it only ends in error once retries are exhausted.

### 4.6 End to end: `session.run_once` / `local-llm pi run` (the entry point)

The code version of the assembly above: install Pi -> start relay -> write config -> run -> close relay -> return `{ok, stage, why, rc, why_killed, final_text, stats, relay, workdir}`
(`stage` = where it stopped: `install` / `relay` / `run`; `final_text` = the last assistant message as recorded in memory by the supervisor, never read back from the truncated event file).
`ok` = exit code 0, not reaped, finished, **and** the last assistant message's stopReason is not `error` / `aborted` (`session.FAILED_STOPS`: Pi 1.4.0 `--mode json`
exits 0 even when the model errored); stopping at relay start adds `relay_error` (exception class name); if Pi won't start, `why` carries its stderr.
Pi's temp dir is private to this run (`tempfile.mkdtemp`, prefix `session.TMP_PREFIX`, 700; via `runner.env_for(tmpdir=…)`) and deleted entirely afterwards --
Pi writes the full text of long bash output there; `relay` is taken after the relay's `close()` (in-flight requests cut at close are already recorded).

```bash
local-llm pi run --base-url http://10.0.0.9:18080/v1 --key-file ~/.config/me/llm.key --caller me \
    --priority background --cwd /path/to/work --prompt @task.md --kind debug \
    --deadline-s 900 --max-requests 60 --json
```

- Thinking level: `--kind` (by task type, `session.KIND_THINKING` = the recommended column in §3.2; errors if the server doesn't accept that level) or `--thinking` (explicit), **exactly one**, no fallback.
- `--deadline-s` / `--max-requests` / `--priority` are required; `--tools` omitted = Pi's built-in read / bash / edit / write (it will modify files in `--cwd`!);
  `--workdir` omitted = a new temp dir (relay log / event stream / config all go there; the path is printed to stderr).
- rc: 0 done; 1 Pi ran but didn't finish normally (reaped / errored, including finishing on a model error); 3 stopped at installing Pi / starting the relay; 2 usage error. Note: an answer truncated at the output cap
  (stopReason `length`) still counts as done here (rc 0, visible in `stats.last_stop`); the device-profile tool loop classifies it as `truncated`.
- Callers manage their own policy: e.g. a caller may reserve code edits for a cloud model and **never** open a Pi entry with edit / write for the local model (using only read-only tools).

### 4.7 Device-profile tool loop: `pi.loop.run` (handed over from Gideon)

The §4.6 pipeline + this package's guard extension: a per-run tool allowlist (read / write / device in `loop.TIERS`), cwd + add_dirs directory fence, per-result / total output caps,
optional scrubbing, distinct failure classes (`text` is always empty when `ok=False`). Rules are in Python (`agent/pi/guard.py`); the extension only forwards, and every failure means "block".
Usage, rules, the failure-class table and a line-by-line mapping from Gideon's `run_loop` (including: bash has no job_wait, and commands still running at `deadline_s` are killed): [pi-loop.md](pi-loop.md).

## 5. Measurements: Pi on the shared engine (2026-10-22)

### 5.1 Effect of engine settings on Pi tasks (E3; all profiles are 27B 8bit)

| Profile | Pi T4 / T5 / T2 / T3-medium (seconds) |
|---|---|
| No speculative decoding | 13 / 79 / 60 / 262 |
| MTP drafts | 9 / 48 / 37 / 158 |
| DFlash 2 (current) | 9 / 46 / 28 / 162 |
| DFlash 2 + APC 8 slots / 12GB + prefill chunk 512 (new default) | 8 / 46 / 34 / 164 |

Speculative decoding helps the agent's **short outputs** too (a ~50-token tool call 9.1 -> 28.8 tok/s). Full comparison of model / quantization / speculative decoding in
[../models/qwen3.8-27b-8bit.md](../models/qwen3.8-27b-8bit.md).

### 5.2 Preemption and interactive requests (E2; one short interactive request every ~12s during the session -- a stress scenario far above real frequency)

| Group | Client / task | Result | Preempted | Interactive first token median / max |
|---|---|---|---|---|
| Old proxy (Chinese-only error messages) | Pi T3 off | Ended in error after 4.3s (died on the first preemption) | 1 | 1.42s |
| Old proxy | Codex+LiteLLM T3 off | Auto-reconnected 6 times, preempted every time, failed after 185s | 11 / 15 | 4.52 / 6.16s |
| Proxy with English markers | Pi T3 off | ✓ fixed the bug (363s; 15 auto retries) | 16 / 26 | 0.97 / 5.35s |
| Proxy with English markers | Pi T3 off (2nd run) | Exhausted 6 retries in one round, still preempted, gave up (287s) | 9 / 11 | 0.97 / 5.34s |

Short interactive requests were **all 200** during agent sessions with a median first token <= 1s => background priority + preemption protects interactive callers, and the cost falls on the agent (the preempted round is redone).

### 5.3 Cross pressure (E3; simultaneously: a Pi session at background priority + an interactive short question with ~13K context every 20s + back-to-back background batch summaries)

| Profile | Pi T3 / T5 (total time · hit rate) | Interactive first token p50 / p95 / max · hit rate | Batch done / preempted / refused |
|---|---|---|---|
| Old default (APC 2 slots, chunk 2048) | ✗ 734s · 38% / ✓ 167s · 16% | 6.2 / 41.1 / 41.9s · 62% | 3 / 12 / 13 |
| New default (APC 8 slots / 12GB, chunk 512) | ✗ 473s · 59% / ✓ 80s · 72% | 2.6 / 32.5 / 33.0s · 85% | 1 / 7 / 8 |
| New default + Pi 10 retries | **✓ 1200s** / ✓ 217s | 2.9 / 36.1 / 38.5s · 83% | 5 / 26 / 12 |

- T3 (code change) couldn't finish under this pressure, not because of the engine: each batch item held the only slot for 40–60s and background requests couldn't clear the proxy queue in time => most agent rounds timed out or were preempted
  until retries ran out. Only "new default + 10 retries" finished => the retry setting in §4.2 must be used with it. The scheduling-layer fix (2026-10-25): batch work moved to
  the **batch priority**, and background agent requests preempt running batch work immediately ([serve.md](serve.md) §4.1) -- batch no longer blocks agents; the table above is from before that change.

## 6. Known limits (engine protocol gaps and client pitfalls)

1. mlx-vlm 0.7.9 (same in 0.7.10) **streaming tool parsing crashes on union-type parameters** (`["integer","null"]` -> `unhashable type: 'list'` in the stream, no `[DONE]`)
   => tool parameters use only string / integer / boolean (the tool loop refuses before starting); requests through the Pi relay get nullable types normalized to a single type (§4.3),
   but real unions (two or more non-null types) still crash -- don't write them in extensions.
2. The engine's `/v1/responses` drops `type:"custom"` tools (Codex's apply_patch) => clients needing the Responses protocol bridge to `/v1/chat/completions` via LiteLLM.
3. Clients that don't send an output cap get the engine's server-side fallback `max_tokens` (2048), and one round with thinking on overflows and is truncated => always set an output cap in client config (Pi's is written from `config.MAX_TOKENS`).
4. Clients judge retryability only by **message text** (Pi 1.4.0) => every retryable error from the proxy / relay carries an English marker, with no numbers that could match a regex.
5. Resending the same request gives byte-identical output (the speculative-decoding profile's RNG is constant without a seed) => degenerate "same command dozens of times" loops can't escape; the relay adds a seed to requests without one.
6. A dead stream left by a killed client canceled the next request into "0 tokens, finished normally": seen once in E1, not reproduced in 16–24 attempts each on 0.7.9 / 0.7.10, so it's unknown whether it still exists.

## 7. Code sandbox: `agent.sandbox` (the model writes Python, code computes the result and returns it)

Why: Qwen is unreliable at counting, summing, date differences and table statistics (model profile caveats; pitfall card `docs/pitfalls/models/qwen-reads-repeated-digits-one-short.md`).
Design decision (2026-10-29): "let the model write Python and have code compute the result for it" was adopted (local MoA / GraphRAG / vLLM were not). Any caller can enable it **per call**:
put the tool into that `toolloop.run`'s `tools` list.

```python
from local_llm.agent import sandbox as SB, toolloop as TL

ok, why = SB.available()                     # can this machine run the sandbox? if not, don't enable the tool (python_tool raises SandboxUnavailable)
tool = SB.python_tool(inputs={"orders.csv": csv_text, "notes.txt": pathlib.Path("~/x.txt").expanduser()})
out = TL.run(client, msgs, [tool], purpose="me.stats", max_tokens=1500, budget_s=300, priority="interactive", max_steps=6)

r = SB.run_python("import csv\nsum(1 for _ in csv.DictReader(open('input/orders.csv')))", inputs={"orders.csv": csv_text})
r.ok, r.kind, r.result, r.stdout, r.error, r.denied
```

### 7.1 Interface

- Tool `python_tool(*, inputs=None, limits=LIMITS, cancel=None, name="run_python")` -> `toolloop.Tool`: a single parameter `code` (string, required;
  passes the §2 union-type check); its description (`describe`) states what it can and can't do, the limits, and this run's input files (names and byte counts). Each model call = a brand-new process
  (variables don't persist across calls). Text returned to the model (`for_model`): first line `ok` or `error[<kind>]: <one clear error sentence>`, then as needed `result: …` / `traceback:` /
  `stderr:` / `stdout:`; total at most `toolloop.TOOL_RESULT_MAX_CHARS` (stdout gets the remaining budget, the cut point states the original length).
- Run directly with `run_python(code, *, inputs=None, limits=LIMITS, cancel=None)` -> `Outcome`: `kind` (table below), `ok`, `error`, `stdout`, `stderr`,
  `result` (if **the last statement is an expression** it's evaluated separately and its `repr` returned, like an interactive interpreter; truncated to `Limits.result_chars`), `exc_type`, `traceback` (line numbers refer to `<llm-code>`,
  with the offending source line), `denied` (privilege violations blocked by the sandbox `[{what, target}]`, recorded even if the code catches the exception itself), `rc`, `wall_s`, `cpu_s`, `peak_mem_mb`;
  `to_dict()` for machines. Errors in the code never raise (only bad arguments raise `ValueError`).
- Inputs `inputs = {relative path: str | bytes | PathLike}`: str is written as UTF-8, PathLike = an ordinary file explicitly named by the caller (its bytes are read);
  placed under `input/` in this run's root (the model code's cwd is the root; there's also a variable `INPUT_DIR`), read-only, and the whole root is deleted afterwards. Names may not be absolute / contain `..` / empty segments.
- Limits `Limits(wall_s, cpu_s, mem_mb, output_bytes, result_chars)`, otherwise `sandbox.LIMITS` (numbers only in code); callers may pass others per call.

| `kind` | When | What `error` says |
|---|---|---|
| `ok` | Finished (`sys.exit(0)` counts) | Empty; when `denied` is non-empty the tool text adds a reminder line |
| `exception` / `syntax_error` | The code raised / didn't compile (`sys.exit(non-zero)` counts as exception) | `<exception class>: <message>` / a syntax-error message |
| `denied` | A violation was refused and the exception propagated: network, starting subprocesses / sending signals, reading outside `input/` and the stdlib, writing files, ctypes, changing resource limits | `sandbox denied: <kind>` with the reason and target |
| `timeout` | Wall clock expired | Not finished within the wall-clock limit, process reaped (sandbox wall-clock limit) |
| `cpu_limit` | CPU time used up (SIGXCPU from RLIMIT_CPU; SIGKILL at the hard limit if ignored) | CPU time exceeded (sandbox cpu limit) |
| `memory_limit` | Physical memory exceeded (reaped when the supervisor sees it; a spike that finishes quickly is judged by the after-the-fact peak and the result discarded) | Memory exceeded (sandbox memory limit) |
| `output_limit` | stdout + stderr exceeded (only the beginning kept) | Output exceeded (sandbox output limit) |
| `crashed` | Exited without returning a result (segfault, `os._exit`) | Process exited without returning a result (rc=…) |
| `unavailable` | Sandbox can't start: not macOS, no sandbox-exec, can't read process memory, Python installed in `$HOME` itself or above it, already inside another sandbox (`sandbox_apply` failed) | Sandbox unavailable (never falls back to running unisolated) |
| `cancelled` | The caller's `cancel` was set (set before the process starts -> not started) | Cancelled by the caller, process reaped |

### 7.2 How isolation works (all rules in the `agent/sandbox.py` header; each layer has its own test locks, and either layer alone blocks)

- **Separate process**: the **real binary** of the caller's own interpreter (`interpreter()`: a venv's python is a symlink -> realpath; Homebrew framework builds also allow the
  `Python.app` it re-execs), `-I -S -B -u -X utf8`: stdlib only, no site-packages, ignores `PYTHON*` env, no pyc writes. Its own process group, the whole group is KILLed when reaped.
  The env is a fresh minimal one (`child_env`: `PATH` / `HOME` / `TMPDIR`, the latter two pointing at this run's root); none of the keys in the caller's env are carried in.
- **Layer 1, kernel**: a deny-by-default `sandbox-exec` (Seatbelt) profile (`profile`). Read = the Python installation, system frameworks / libraries / dyld cache / timezone database
  (`SYSTEM_READ_ROOTS`), package-manager library dirs (`LIB_READ_ROOTS`; extension modules link to openssl / mpdecimal / xz), this run's root; parent directories of these paths and the timezone symlink chain
  get metadata only (`META_LITERALS` / `ancestors`); writes only to `/dev/null`; no network, fork / other exec, `$HOME`, global metadata, sysctl or mach services.
  Paths are passed via `-D` parameters; the profile text only uses `(param "…")`. Why these rules (the root itself, the `/var` symlink, framework re-exec): pitfall card
  `docs/pitfalls/agent/seatbelt-profile-for-python-needs-root-and-symlink-metadata.md`.
- **Layer 2, in the interpreter**: the bootstrap `sandbox_child.py` first lowers CPU / file size / core limits, then installs an audit hook (`sys.addaudithook`, cannot be removed once installed) which uses
  the same readable roots as the kernel layer (`read_roots`) to judge open / listdir / sqlite3, and blocks socket / process events / ctypes / setrlimit, raising a `PermissionError` with the reason
  (so the model immediately knows what to change). The audit hook itself is not a security boundary (PEP 578), so it's only the second layer; the kernel layer is the boundary.
- **Resources**: the parent checks wall clock, cancel and output bytes every `POLL_S`; CPU time is the child's RLIMIT_CPU; macOS won't lower RLIMIT_AS / RLIMIT_DATA => the parent watches
  phys_footprint (libproc `proc_pid_rusage`) plus the `wait4` peak afterwards (pitfall card `docs/pitfalls/agent/macos-refuses-memory-rlimits.md`).
- **Platform**: macOS only (host and callers are Macs). Elsewhere `available()` says why and `run_python` returns `unavailable`; never runs unisolated.
- Health check `local-llm sandbox check [--json]`: tries one violation against each wall (temporary "secret" file, loopback listening port, listing `$HOME`, subprocess, write, timeout, CPU, two kinds of memory, output),
  and repeats read / list `$HOME` / network **against the kernel layer alone**; rc 0 all sealed / 1 a wall leaked or misclassified / 3 can't start. Try a snippet by hand:
  `local-llm sandbox run --code @x.py --input orders.csv=./orders.csv [--json]` (rc 0 ok / 1 code didn't succeed / 3 can't start / 2 usage error).

### 7.3 Measurements (2026-11-01, friday; Qwen3.8-27B-8bit, thinking off, background priority, via the work-side client)

| Question (input files) | Truth | Asked without tools | With `run_python` (model's own code -> answer) | Time |
|---|---|---|---|---|
| How many times the character 的 occurs in a 117-character Chinese passage (Chinese input on purpose) | 12 | 12 | `text.count('的')` -> 12 | 6.7s |
| Total of 11 October transactions | 1111.80 | 1111.80 | `float` accumulated line by line -> 1111.80 | 9.4s |
| Days 2026-02-14 -> 2026-11-01; days 1990-07-23 -> 2026-11-01 | 260 / 13250 | ✗ 261 / 13224 | `date` subtraction -> 260 / 13250 | 9.4s |
| In a 12-row order table, how many are paid and their total | 7 / 1589.49 | ✗ 7 / 1489.49 | read the column names first, then `csv` + `Decimal` -> 7 / 1589.49 | 17.6s |

- With the tool 4/4 correct, without it 2/4; the model called the tool on its own for every question (twice for the table: inspect the structure first, then compute). All four code snippets went verbatim into a replay test
  (`tests/test_sandbox.py::test_counting_questions_replayed_through_the_tool_loop`).
- One sandbox run (start sandbox-exec + interpreter + finish) takes about 25–100ms; all 15 checks of `local-llm sandbox check` pass.

### 7.4 Known limits

- Stdlib only (no pandas / numpy); needing other packages = not this path. No file writes: keep intermediate results in memory (`io.StringIO`, `sqlite3.connect(':memory:')`).
- Memory supervision is polling: a spike between two samples can't be stopped (it's reaped after the spike, or judged over the limit afterwards); the limit means "can't hold it for long", not a hard ceiling.
- Apple marks `sandbox-exec` deprecated, but it works fine on macOS 27; if it disappears / changes behavior, `available()` / `sandbox check` will say so first. If the caller is already inside another Seatbelt
  sandbox (e.g. a sandboxed agent session), nesting fails -> `unavailable`.
- Inside the sandbox `os.cpu_count()` is None, `os.uname()` / `platform.*` raise PermissionError, `pwd.getpwuid()` finds no user (no sysctl / mach services,
  so `import ctypes` also fails at the kernel layer). The whole Python installation is readable (site-packages included, though not on sys.path), so stdlib sources are readable
  -- not a secret; an installation at or above `$HOME` makes `available()` report unavailable (otherwise `$HOME` would be readable).
- No Linux backend (would need bubblewrap or user namespaces + read-only mounts; a separate task if ever needed).
