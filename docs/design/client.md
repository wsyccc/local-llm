# Client design doc: `local_llm.client` (standard library only)

> **Who reads this**: anyone calling the local model service from their own program (the work-side dev harness's adapter layer, Gideon, future callers); anyone changing the client's timeouts, retries,
> context budget or stop reasons.
> **All rules live in code** (this doc only points; it never restates constants; code names are relative to `src/local_llm/`):
> `client/core.py` (interface contract, failure classes, stop reasons, backoff, timeouts), `client/keysource.py` (where the key comes from), `client/capabilities.py` (server capabilities),
> `client/context.py` (budget, token estimates, images, trimming / chunking), `client/reach.py` (how to reach the proxy), `client/embed.py` (embedding),
> `client/websearch.py` (web search, design doc [websearch.md](websearch.md)).
> Server side: [serve.md](serve.md); tool loop / Pi: [agent.md](agent.md); Gideon integration: [../integration/gideon.md](../integration/gideon.md).
> Origin: migrated from a sibling dev harness's local-LLM client (`lib/localllm`); that harness's own summary format, NAS key retrieval and caller registry stayed there.

## 1. Where the contract comes from

### 1.1 Design decisions (dated; don't change the semantics)
- 2026-10-18: every call is **stateless**: never keep an ever-growing conversation on the model side; each call gets the minimum material needed for the job; a single request has a hard cap (§4).
- From the original harness design: OpenAI-compatible API only, with a standalone client (never just swap another CLI's model parameter for a local model name); invalid results get **one bounded correction**
  (`Client.run`); the model only produces material (summaries, compression, descriptions, drafts); counting / data extraction is done by code.
- 2026-10-21 measurement: vision **reads a run of identical digits one short** => amounts / numbers are re-checked by code (the server capability `model.caveats` reports this verbatim).
- 2026-10-22: machines outside the allowlist such as a MacBook are **forwarded through server on demand** (§6).
- 2026-10-25: model facts are read from the server's `GET /v1/capabilities`; callers never hard-code them; Gideon's 7 requirements (table below) became this library's interface contract.

### 1.2 Where Gideon's 7 requirements land (Gideon is the second user; don't regress these)

| # | Requirement | Where (code) |
|---|---|---|
| 1 | Pure-stdlib runtime; Python 3.13–3.15; pinned by git tag | `pyproject.toml` (`dependencies = []`, `requires-python`); installation in [../integration/gideon.md](../integration/gideon.md) §1 |
| 2 | The caller provides the key (callback or mode-600 file); the library never fetches from a secret store itself | `client/keysource.py::as_key_fn` / `KeyFile` / `read_key_file` (refuses permissions wider than 600); passing a string = treated as a **file path** (never accepts a plaintext key as an argument) |
| 3 | Tools are defined by the caller: Python function tools use the library's simple tool loop (not Pi); multi-step read/write / running commands uses Pi | `agent/toolloop.py::run`; `agent/pi/` ([agent.md](agent.md)) |
| 4 | Priority is required on every call; thinking levels are read from the server | `core._check_priority` + `Client._call` checks against `caps.priorities`; `core.thinking_fields` only accepts `caps.thinking_efforts`; same in the relay (`agent/pi/relay.py::Relay.start`) |
| 5 | Retries change the seed; no effort field when thinking is off | `Client._attempts` (when `seed` isn't pinned, drawn fresh per attempt, `Client.rand_seed`; `run`'s correction round changes it too); `core.thinking_fields(None)` writes only the switch field = false; `core.build_body` refuses fields the engine ignores (`forbidden_fields`) and refuses seed / thinking fields smuggled via `extra` (`reserved_fields`) |
| 6 | Structured results + stop reasons (normal / truncated / timeout / preempted / queue full) | `core.Result` / `core.STOP_REASONS` / `core.stop_reason_of`; the tool loop also has `toolloop.STOP_MAX_STEPS` |
| 7 | Every release updates the CHANGELOG | `CHANGELOG.md` at the repo root (version in `local_llm.__version__`) |

Why rules 4 and 5 exist (measured 2026-10-25 against `10.0.0.9:18080`, facts recorded in `models/qwen3_8_27b_8bit.py::THINKING`): sending only the top-level effort field turns thinking on;
sending neither = no thinking; the engine ignores `chat_template_kwargs`; values outside the valid levels make the engine return 500; identical requests without a seed produce identical output (a retry is wasted).
Old clients that don't send a priority are handled by the proxy as "caller-declared priority" -- which is how Gideon's batch jobs ended up jumping other callers' background queue at interactive priority.

## 2. Usage

```python
from local_llm.client import Client, KeyFile
from local_llm.client import core as CL, context as X

c = Client(base_url="http://10.0.0.9:18080/v1", key=KeyFile("~/.config/me/llm.key"), caller="me",
           on_record=my_ledger.append)                      # one usage row per chat / run (no content); omit = no recording
caps = c.capabilities()                                      # server capabilities (cached in-process for core.CAPS_TTL_S; without base_url it follows route:
                                                             #   direct / forwarded via another machine / unreachable -> CapsError(kind="forbidden"))

r = c.chat([{"role": "user", "content": "…"}], purpose="me.ask", max_tokens=800, budget_s=120, priority="interactive")
r = c.chat([{"role": "user", "content": [CL.text_part("Describe this image"), CL.image_part(png_bytes)]}],
           purpose="me.image", max_tokens=800, budget_s=120, priority="interactive", stream=True, on_delta=print)
r = c.chat(msgs, purpose="me.tools", max_tokens=400, budget_s=60, priority="interactive", tools=[...], tool_choice="auto")
r = c.chat(msgs, purpose="me.think", max_tokens=4000, budget_s=300, priority="background", thinking="medium")
r = c.run(msgs, validate=lambda text: [] if text.strip().startswith("{") else ["must be JSON"],
          purpose="me.json", max_tokens=1500, budget_s=600, priority="background")   # validate + at most one correction
if r.ok:
    r.text, r.tool_calls, r.reasoning, r.stop_reason            # complete / truncated
else:
    r.failure, r.advice, r.stop_reason, r.retry_after_s, r.detail
```

- `Client(...)` requires: `base_url` (the proxy's OpenAI-compatible address `http://<host>:<port>/v1`; this library knows no machines), `key`, `caller` (written into
  the `on_record` row; the proxy identifies callers by key, not by this). Optional: `route` (§6), `on_record`, `off_env` (name of a local kill-switch env: non-empty and not `0` ->
  everything `disabled`, no requests sent; omit = no switch), `caps_ttl_s`.
- `chat` / `run` require `purpose` (short machine-readable name, `core._PURPOSE_RE`; goes into `on_record` and the proxy usage log's `model` = `local_llm/<purpose>`),
  `max_tokens`, `budget_s` (how long this step may wait at most), `priority` (only values in the server's `caps.priorities`). None of these has a fallback: output length, wait time and priority are the caller's decision.
- `thinking`: `None` = off; otherwise must be one of `caps.thinking_efforts`, anything else is a `ValueError`. Temperature, seed and thinking fields are written **explicitly** into the request (never relying on engine defaults).
- `seed`: omitted = a random seed drawn fresh per attempt (`Result.seed` records the last one actually sent); given = reproducibility wanted, used every time.
- `min_attempt_s` (optional, `chat` / `run`): every retry after a backoff, and `run`'s correction round, needs at least this many seconds left before starting (`core.attempt_floor`; omitted / smaller =
  the library floor `core.MIN_ATTEMPT_S`). Not enough -> don't start: the retry path returns the previous failure (preempted / queue timeout = `failure="unavailable"` + `retry_after_s`, TRANSIENT),
  the correction path returns `invalid_output` (text cleared, same as still invalid after correction; record the first-round text in `validate`). **Background batch callers with thinking on should set it** (about their slowest round): with only the library floor, a preempted call with tens of seconds left still starts again,
  runs into the total budget cut, gets discarded entirely and wastes engine time (§5; pitfall card `docs/pitfalls/client/retry-without-a-rounds-time-left-wastes-the-engine.md`).
  Not governed by it (unchanged): the first attempt always goes out (whether it's enough was the caller's decision when choosing `budget_s`); the capability-probe backoff before it and the single attempt after a 401 key swap only respect the library floor
  (the engine hasn't computed anything for the key swap yet; blocking on it would report an unsent new key as `auth`).
- `tools` / `tool_choice` / `response_format` are passed through as-is; `tool_calls` in the answer are returned as-is (streaming merged by `index`, `core.merge_tool_call_deltas`).
  `extra={...}` may only add keys not already in the body; colliding with an existing field, writing a field the engine ignores (`caps.thinking_ignored_fields`), or writing `seed` / the thinking switch / effort fields
  (these are only allowed via parameters: otherwise an effort field could sneak thinking on while it's off, or a pinned seed would stop retries from changing it) -> `ValueError` (`reserved_fields` in `core.build_body`).
- **Every priority other than interactive (background / batch) is always sent streaming** (regardless of `stream`; `core.must_stream`): only streaming requests can be preempted by the proxy (for non-streaming ones the engine
  generates the whole thing and nobody can yield). `Result` is the same as non-streaming.
- Images: `CL.image_part(bytes)` accepts only PNG / JPEG / GIF / WebP, packed as a data URL (never an external link for the engine to download); if the server says the current engine profile can't see images ->
  `vision_unsupported`, no request sent.
- `on_record(row)`: shape `core.ledger_row` -- who, purpose, priority, thinking level, seed, result, failure class, stop reason, tokens, duration, status of each attempt;
  never any prompt / answer / image / error text / key. A raising callback doesn't change the result (one stderr line). A Ctrl-C records one `status=stopped` row and then propagates as usual.

## 3. Interface contract: "degrade immediately"

`chat` / `run` / `embed` / `web_search` **never raise** (bad arguments = `ValueError`, a programming error; Ctrl-C propagates as usual = stop, not caught). `ok=False` means it can't be done this time:
the client has already done all the backoff it can within `budget_s` (§5); callers must not wrap it in another retry layer.

| `failure` (`core.FAIL_*`) | When | Request sent? | Client retries itself? | `advice` | `stop_reason` |
|---|---|---|---|---|---|
| `disabled` | `off_env` is on | No | — | `fallback` | `rejected` |
| `not_allowlisted` | This machine is neither direct nor registered for forwarding (§6) | No, and **no key fetched** | — | `fallback` | `rejected` |
| `vision_unsupported` | Has images, current engine profile can't see images | No | — | `fallback` | `rejected` |
| `context_overflow` | Estimated input > `input_budget` (§4) | No | — | `fallback` | `rejected` |
| `no_key` | Key callback / file yields no key | No | — | `fallback` | `rejected` |
| `incompatible_server` | No capabilities endpoint / unknown `api_version` | No | — | `fallback` | `rejected` |
| `forbidden` | 403 (source not allowlisted / path not allowed) | Yes | No | `fallback` | `rejected` |
| `auth` | 401, still refused after one key swap (`key_fn(force=True)`) | Yes | One key swap | `fallback` | `rejected` |
| `bad_request` | 400 / 404 / 405 / 409 / 411 / 413 / 415 / 422 (caller bug) | Yes | No | `fallback` | `rejected` |
| `busy` | 429, still busy when backoff no longer fits the budget (or the per-attempt floor, §5) | Yes | Per `Retry-After` | `defer_or_fallback` | Per the proxy's `reason`, otherwise `queue_full` |
| `unavailable` | 502 / 503 / 504 (queue timeout / preempted / engine or proxy restarting), backoff no longer fits the budget (or the per-attempt floor, §5) | Yes | Per `Retry-After` | `defer_or_fallback` | Per `reason`: `preempted` or `unavailable` |
| `unreachable` | Can't connect to the proxy / stream closed by the other side before `[DONE]` with no error event / forwarding can't start | Depends | Per `core.BACKOFF_S` (no retry if forwarding can't start) | `defer_or_fallback` | `unavailable` |
| `server_error` | Other 5xx / in-stream error reported by the engine | Yes | Yes | `fallback` | `error` |
| `timeout` | Header / first-byte / mid-stream / total budget timeout (`detail` says which, §5) | Yes | No | `fallback` | `timeout` |
| `bad_response` | 200 but the body is unrecognizable | Yes | No | `fallback` | `error` |
| `invalid_output` | `run` validation fails and still fails after one correction (or no budget for a correction, or the first round hit the output cap without writing a single character of answer -- neither is corrected, text cleared, §2 `min_attempt_s` / §4) | Yes | One correction round | `fallback` | `error` |
| `search_failed` | `web_search` only: the proxy says the search backend is broken (502 `search_failed`) | Yes | **No** | `fallback` | — (`WebSearchResult` has no stop reason) |
| `search_inconclusive` | `web_search` only: no results and some engines failed = can't tell (502 `search_inconclusive`) | Yes | **No** | `fallback` | — |

- `advice`: `fallback` = switch to another model / give up now; `defer_or_fallback` = the service is **temporarily** unavailable (`core.TRANSIENT`): non-urgent work comes back after `retry_after_s`,
  urgent work falls back immediately as usual -- don't switch to an expensive cloud model just because of one engine reload.
- `core.CONFIG_FAILURES` = service-level failures that won't fix themselves no matter how long you wait: a batch caller seeing one stops the round instead of hitting it item by item; if it persists, wire it into the caller's own persistent-fault gate
  (alert only after N in a row, report once per period). **The client doesn't alert**: it doesn't know how urgent the work is.
- `stop_reason` (`core.STOP_REASONS`) is a one-word classification for humans / logs; when the proxy gives a machine-readable reason (`reason` in the error body, [serve.md](serve.md) §4.2) that wins
  (preemption and queue timeout are both 503 and can only be told apart by it). With `ok=True` it's `complete` or `truncated` (`finish_reason == "length"`, `Result.truncated`).
- `detail` = one human-readable sentence (error body shortened, key scrubbed; never goes into `on_record`).

## 4. Context budget and trimming (`client/context.py`, pure functions)

- **Hard cap** `context.input_budget(max_tokens, window=caps.context_window)` = window − this call's output cap − `context.SAFETY_TOKENS`.
  Estimated input over it -> the client doesn't send (`context_overflow`); the caller splits first. The window comes from server capabilities, never hard-coded.
- **Packing material** (trimming / packing material to fill exactly) should not use the engine window: the fuller it is, the longer prefill takes (slower with length: 14.6K 391 tok/s -> 42.7K 307 tok/s), and the caller's wall-clock
  budget would have to be recomputed => the caller picks its own packing window, and `context.pack_budget(max_tokens, pack_window=…, window=caps.context_window)` takes the smaller of the two.
  (When the engine window went from 32K to 64K on 2026-10-22, the callers' packing window stayed at 32K: their wall-clock budgets were set for a full 32K.)
- With `run` (which may do a correction round), first-round material uses `core.run_input_budget(max_tokens, window=<packing window>)`: the correction round resends the first-round answer plus the correction note
  (measured: material trimmed to `input_budget` overflowed the window in the correction round, 31,376 > 30,244, wasting 100 seconds). When the answer was truncated, the correction note puts "write shorter" first
  (`core._with_truncation`; measured: reporting only "JSON not closed" made both rounds fill up and truncate).
- First round **hit the output cap without writing a single character of answer** (`core.empty_cut`: with thinking on, thinking ate all of `max_tokens`) -> no correction, straight to `invalid_output`
  (the first item of the problem list says the cap was reached, and that thinking ate it when there is a reasoning segment; `detail` starts with "first round wrote no answer at all"): the correction round's assistant would be an empty string with the same thinking level and output cap,
  so it would certainly be truncated again (2026-11-06 drafting ledger on server: most first rounds were like this, and each correction round was wasted). `validate` is still called once with the first-round (blank) text.
  The next step is the caller's: raise `max_tokens` / lower the thinking level / use smaller batches. An empty answer that finished normally (`stop`) is corrected as usual.
  Pitfall card `docs/pitfalls/client/empty-answer-cut-at-the-cap-is-not-corrected.md`.
- Material that doesn't fit: `context.fit_head_tail` (keeps a short head + a long tail, with one elision line in the middle saying how many lines / tokens were dropped -- logs have "newest last");
  to read everything, split with `context.chunk_lines`, process chunk by chunk, then merge.
- With tools, the tool definitions count as input too (`Client._call`). Per-message template overhead is `context.MESSAGE_OVERHEAD_TOKENS` (measured 2026-10-21: a 9-character question was reported as 17 tokens by the engine).

### 4.1 Calibrating token estimates (2026-10-21, real Qwen3.8 tokenizer on friday; `context.estimate_tokens`)

Caller machines don't have the model's tokenizer => estimate **high** by character class: 1 per CJK / full-width character, 1 per digit (Qwen splits numbers digit by digit), 1 per punctuation / symbol,
1 per `context.LETTERS_PER_TOKEN` consecutive letters, 1 per newline, other whitespace free. Compared against real material (estimate / actual):

| Material | Characters | Actual tokens | Estimate / actual |
|---|---|---|---|
| Python source | 25,184 | 8,235 | 1.48 |
| Chinese design doc | 12,933 | 6,892 | 1.24 |
| English prose | 2,786 | 563 | 1.67 |
| English source (stdlib json) | 14,021 | 3,832 | 1.57 |
| git log (hashes + dates) | 12,761 | 7,598 | 1.10 |
| jsonl ledger | 20,000 | 6,778 | 1.66 |
| pm2 log | 7,450 | 4,311 | 1.14 |
| README (mixed Chinese/English) | 32,330 | 13,813 | 1.38 |
| session transcript jsonl | 21,703 | 9,613 | 1.41 |

All >= 1 (never underestimates); tightest is hash / date-dense material (1.10). **Recalibrated 2026-11-29 after switching to Inkling-2-Mini** (same estimator, against the Inkling tokenizer): session transcript 1.23,
pm2 log 1.28, English transcript 1.23, Chinese design doc 1.12, Python source 1.19, git log 1.43 -- still all >= 1; images estimated with the Qwen formula below also overestimate Inkling's actual counts
(366 / 450 / 382 / 478 / 882 vs 256 / 302 / 259 / 339 / 579) => the estimator needs no change ([../models/inkling-2-mini-sq20.md](../models/inkling-2-mini-sq20.md) §4). Measured: a 66KB pm2 log after trimming estimated 29,470 for the first round, engine total for both rounds 50,456 (second round = first round +
first-round answer + correction note); one 994×1464 screenshot + caption estimated 1,588, engine reported 1,541. Never switch to "bytes / 4": logs / JSON / hashes are dense in digits and punctuation,
measured 1 byte ≈ 0.44–0.73 tokens, so /4 underestimates by more than half. Changing the model (new tokenizer) requires recalibration.

### 4.2 Images

`context.image_tokens(height, width)` uses the same formula as Qwen3.8 VL preprocessing (`context.smart_resize`: sides aligned to `IMAGE_FACTOR` pixels, total pixels clamped to
[`IMAGE_MIN_PIXELS`, `IMAGE_MAX_PIXELS`]) => tokens = (height/32) × (width/32) + 2. A 2880×1800 retina screenshot is about 5,000 tokens, capped at 16K tokens per image
-- with many images, downscale first. Dimensions are read only from the data URL's file header (`context.image_size`); unrecognized images are counted at the cap and mentioned in `detail`.

## 5. Retries, backoff, timeouts (all within `budget_s`; constants and their rationale in the comment block in `client/core.py`)

| Situation | What the client does |
|---|---|
| 429 / 502 / 503 / 504 / other 5xx | Back off and retry per `Retry-After` (or `core.BACKOFF_S` if absent); **if the wait + the per-attempt floor (below, "minimum time left per attempt") exceeds the remaining budget -> don't wait, return immediately** with `retry_after_s` |
| `error` event in the stream (added by the proxy: preempted / engine disconnected before the stream ended / proxy restarting for a code swap) | Same as above using the event's `code` / `retry_after`; never retry an attempt that already delivered text to `on_delta` (it would deliver the text twice), return it directly |
| Stream closed by the other side before `[DONE]` with no error event (e.g. the proxy was SIGKILLed and couldn't send a notice) | Treated as a transport failure: `unreachable` (TRANSIENT), backoff and retry like "can't connect" |
| Asked for streaming, server returned a single JSON body | Parse as non-streaming |
| Can't connect (refused / timeout / no route) | Per `core.BACKOFF_S` (a proxy code-swap restart takes about 1 second; pm2 relaunches every few seconds when the NIC isn't up) |
| 401 | Call `key_fn(force=True)` to re-fetch the key once and retry (the key was just rotated); still 401 -> `auth` |
| 403 / 400 class | No retry (config / caller bug) |

- Fetching server capabilities (when not cached) that can't connect is handled the same way: re-ask per `core.BACKOFF_S` within the budget (`Client._caps_within`); 403 / unknown version / unrecognizable answer return immediately.
- Total attempts `core.MAX_ATTEMPTS` (including the 401 key-swap attempt); no pointless backoff after the last failure.
- **Minimum time left per attempt** (`core.attempt_floor`: the caller's `min_attempt_s`, or `core.MIN_ATTEMPT_S` if omitted / smaller): if what's left after backoff isn't enough -> don't wait, don't start,
  return this attempt's failure + `retry_after_s` (the end of `detail` says how long to wait, the per-attempt minimum and what's left); oversleeping and waking with too little left also doesn't start. The first attempt, the capability-probe backoff
  and the 401 key-swap attempt only respect the library floor (see `min_attempt_s` in §2). Why the caller must set it:
  on 2026-11-06, chat drafting on server (thinking on, 300s+ per round) was preempted / timed out in queue by interactive calls, then restarted with only tens to two hundred-odd seconds left -> cut at the total budget,
  the whole round discarded, engine time wasted. The library doesn't know how long a round takes for this caller; it only guards the floor below which "a started attempt can never finish".
- Change the seed on every attempt (when not pinned): identical requests without a seed produce identical output, so a retry would be wasted (§1.2 rule 5).
- **Waiting for response headers** `core.header_timeout` = proxy queue cap (for that priority, server capability `queue_wait_max_s`) + `core.after_admit_s`
  (streaming: the first-byte part `core.first_byte_timeout(estimated input)` = `FIRST_BYTE_BASE_S` + input / `PREFILL_TPS_FLOOR`; **non-streaming adds the full generation**
  `max_tokens / DECODE_TPS_FLOOR`, since the engine only responds when done). The two parts are computed separately and added -- with only the first-byte part, (1) long non-streaming outputs always time out falsely (measured: 11.8K input,
  false timeout at 79s non-streaming); (2) a request admitted at the last moment doesn't get enough time for prefill.
- Rationale (measured): prefill 400–490 tok/s idle with short input, slower with length (14.6K 391 -> 42.7K 307), about 10% slower under load => `PREFILL_TPS_FLOOR` uses a conservative floor,
  so a 42.7K input near the top of the 64K window (measured 139s) still fits; decode 15–18 tok/s with speculative decoding, 9.4–9.8 without => `DECODE_TPS_FLOOR` uses the floor.
- Once streaming has produced content, the wait between chunks is at most `core.IDLE_TIMEOUT_S` (decoding a chunk takes tens of ms; no new chunk for that long = stuck); everything is clamped by the total budget.
- **A timeout's `detail` names the limit that actually expired** (`core.timeout_detail` / `core.capped_by_budget`): each wait = min(this phase's own limit, remaining total budget).
  If the remaining total budget is smaller -> starts with `core.BUDGET_SPENT` and says what was still being waited on (headers / first byte / stream still producing + how long ago the last chunk arrived / non-streaming waiting for the full answer)
  and how long this request had run; otherwise it's the phase's own message ("header wait timed out (Ns)" / "first byte timed out (Ns)" / "no new data for Ns mid-stream"). The failure class is always `timeout`
  and never retried -- only the message differs. Why: on 2026-11-01 a two-round chat draft was cut at the 600s total budget and the old message said "no new data for 60s mid-stream", when the longest gap between chunks
  was actually 0.73s (pitfall card `docs/pitfalls/client/budget-cut-is-not-a-stall.md`). "Total budget used up" = the job needs more time than the `budget_s` given: raise the budget /
  split it / do the correction round separately; don't go investigating whether the proxy or engine is stuck.
- **Queue budget header**: every request carries the server capability `queue_budget_header` = `core.queue_budget_s` (remaining budget − `after_admit_s`): if the proxy hasn't admitted it by then it returns
  503 immediately (TRANSIENT), instead of the budget draining in the queue and getting recorded as `timeout`.
- Interactive calls with long output (hundreds of tokens or more) should still use `stream=True` (consume as it arrives; non-streaming header waits already include the full generation).

## 6. How this machine reaches the proxy: direct / forwarded via another machine / unreachable (`client/reach.py`)

The proxy's source allowlist (deploy config `allowed_peers` + host pf) admits only a few machines; once pf is installed, sources outside it are **dropped** (no 403), so without deciding up front you'd wait
"connect timeout × retries + backoff" ≈ 36 seconds => decide the route by **machine name** first (never by IP). "What this machine is called, which machines go direct, who forwards via whom, the forwarder's ssh alias" are all the **caller's**
machine inventory, passed in by the caller (this library knows no machines):

```python
from local_llm.client import reach as R
route = lambda: R.plan(my_machine_name(), {"server": "server-remote"},
                       direct=("server", "rusty", "friday"), forward={"macbook": "server"})
c = Client(base_url="http://10.0.0.9:18080/v1", key=KeyFile("~/.config/me/llm.key"), caller="me", route=route)
```

- `reach.plan` -> `direct` / `forward` (via the ssh alias `fleet_ssh[forwarder]`) / `blocked`. Machine name unreadable -> go direct as usual (can't tell != no);
  forwarding needed but the forwarder has no ssh alias / in neither list -> `blocked` => `not_allowlisted`: no request, **no key fetched**. No `route` = direct to `base_url` (`reach.fixed`).
- `forward`: for **this one call** starts `ssh -L 127.0.0.1:<free port>:<proxy host>:<proxy port> <alias> "cat >/dev/null"` (`reach.forward_argv`), sends the request to the local port,
  and closes it when the call ends; the proxy sees the forwarder as the source (allowlisted), so neither pf nor the proxy needs changing. `run`'s correction round starts its own. Forwarding fails to start -> `unreachable`; never keep restarting forwarding within the budget.
- No resident processes, no orphans: the remote command reads stdin; when the local side closes the pipe (or this process is killed and the kernel closes it) -> remote cat exits -> session ends -> forwarding goes away (`-N` can't do that);
  `ControlMaster=no` / `ControlPath=none` avoid connection multiplexing; `ExitOnForwardFailure=yes` exits immediately if the port can't bind, then retries with another port (`reach.BIND_TRIES`);
  `ServerAliveInterval` lets a long streaming call break the stream (TRANSIENT) when the forwarder disappears instead of hanging until the budget runs out.
- Embedding and the Pi relay use the same rule (`Client.route` + `reach.endpoint`).

## 7. Embedding (`Client.embed` -> `client/embed.py`)

```python
r = c.embed(["how to look up a session"], input_type="query", priority="query", budget_s=15)          # input_type: query / document
if r.ok: r.vectors[0]          # L2-normalized list of floats; r.dim / r.model / r.tokens / r.truncated
else:    r.failure, r.advice, r.retry_after_s
```

- Same proxy, same key, same failure classes and "degrade immediately" contract; the server picks the model (capability `embed`); the caller only states `input_type` (only those the deploy config grants it,
  [deploy-config.md](deploy-config.md) §4.1) and `priority` (`query` for interactive lookups / `batch` for bulk indexing). Item count <= capability `embed.max_inputs`.
- `batch` gated by the proxy (429, yielding to generation / heavy host work) -> **no waiting in the client**: straight to `failure=busy` + `retry_after_s` (whether / how long to wait is the caller's call);
  only `query` backs off and retries within the budget. No embedding configured on the server -> `incompatible_server`.
- Decide the route first (§6), then probe `/healthz` (only requires the **connection** to succeed: proxy says 403 -> `forbidden`; connected but slow to answer = the proxy is waiting on the generation engine, send anyway -- embedding doesn't use that engine;
  `skip_health=True` skips it). `on_record` is not called (the proxy logs every one per caller).
- Server contract, yielding rules, measurements: [embedding.md](embedding.md).

## 7.1 Web search (`Client.web_search` -> `client/websearch.py`)

`r = c.web_search("<query>", purpose="me.lookup", budget_s=45)` -> `WebSearchResult` (`ok` / `results` / `unresponsive_engines` / `failure` …).
Same proxy, same key, same failure classes; 429 / 503 back off per `Retry-After`, a broken backend / inconclusive result is not retried. Full text (interface, rules, the tool for the model
`agent/websearch.py`): [websearch.md](websearch.md).

## 8. Command line (caller side; any allowlisted machine, `bin/local-llm` or `local-llm` after installing the package)

```bash
local-llm capabilities --base-url http://10.0.0.9:18080/v1 --json          # server capabilities (no key needed)
local-llm health --base-url http://10.0.0.9:18080/v1 --json                # proxy /healthz (no key needed); rc 0 healthy / 1 not
local-llm estimate notes.md app.log --max-tokens 1500 --base-url http://10.0.0.9:18080/v1   # token estimate + input budget (or --window W to skip asking the server)
local-llm ask --base-url http://10.0.0.9:18080/v1 --key-file ~/.config/me/llm.key --caller me --purpose demo.ask \
    --max-tokens 800 --budget-s 120 --priority auto --instruction @prompt.txt --input-file app.log --json
local-llm ask --base-url http://10.0.0.9:18080/v1 --key-file ~/.config/me/llm.key --caller me --purpose demo.image \
    --max-tokens 800 --budget-s 300 --priority interactive --thinking medium --instruction 'Describe this image' --image shot.png --stream
```

- `web-search`: one web search, print the results (no model involved); flags and rc in [websearch.md](websearch.md) §7.
- `ask`: `--key-file` must be a mode-600 file; `--priority auto` picks by length (`core.ask_priority`: `interactive` only if the engine time estimated at floor speed fits within the interactive queue cap,
  otherwise `background` -- interactive calls don't preempt each other, so one long interactive request would push others into 503); `auto` is for the command line only, code callers pass the priority explicitly.
  `--thinking` omitted = off. `--json` prints `{ok, text, failure, advice, stop_reason, detail, retry_after_s, priority, usage, duration_s, seed}`.
  rc: 0 done, 3 can't be done this time (see `failure` / `advice`), 2 usage error.
- `--config <deploy config>` can replace `--base-url` (uses `Deploy.base_url()`; handy on the host).

## 9. Field verification (2026-10-21, rusty -> friday proxy, resident profile vlm-dflash2; from the original harness client era, same interface contract)

| Scenario | Result |
|---|---|
| One sentence (non-streaming / streaming) | 2.8s / first byte 0.27s (prefix cache hit); one ledger row, no content |
| Compress a real 66KB pm2 log (trim + validate) | 73 lines elided in the middle; first round 110s (first byte 62s) failed validation -> one correction round 35s passed; prompt total for both rounds 50,456 tokens |
| Describe a 994×1464 payment-page screenshot | 22s (first byte 4.7s); page structure, selected item, three amounts and countdown all read correctly |
| tools (non-streaming / streaming) | both return `finish_reason=tool_calls` + correct function name and arguments |
| Kill-switch env on / port nobody listens on / machine outside the allowlist | `disabled` (no request) / `unreachable` after one backoff then `defer_or_fallback` / 403 `forbidden` (before pf was installed; after that it's a drop => §6 decide the route first) |
