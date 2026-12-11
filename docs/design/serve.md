# Server design: one engine, many callers (`local_llm.serve`)

> **Who reads this**: anyone who brings up / switches profile / restarts / tears down the local model service on the host
> (currently friday, M5 Pro 64GB); anyone changing the proxy, scheduler, usage log or `/v1/capabilities`; callers who want to know
> "why am I queued / why was I preempted / what does `reason` in a 503 mean".
> **Single sources of truth** (this doc only points at them, ⛔ it does not restate numbers; code names are relative to `src/local_llm/`):
> - Model facts (window, thinking fields, valid efforts, vision, draft model, APC, measured peaks per profile) → `models/<model>.py` (current: `models/inkling_2_mini_sq20.py`; previous: `models/qwen3_8_27b_8bit.py`);
> - How this host runs it (address, port, allowlist, callers, where keys / logs / venvs live, which profile is resident) → deploy config `deploy/<host>/serve.json`, design doc [deploy-config.md](deploy-config.md);
> - Protocol constants shared by every deployment (paths, headers, queue / preempt / drain durations, machine-readable reasons) → `serve/config.py`;
> - Scheduling rules → `serve/sched.py`; forwarding / error envelopes / shutdown → `serve/proxy.py`; health check → `serve/health.py`.
>
> Related: client [client.md](client.md) · agents (tool loop / Pi) [agent.md](agent.md) · embedding [embedding.md](embedding.md) ·
> web search [websearch.md](websearch.md) ·
> host operations [operations.md](operations.md) · model measurements [../models/inkling-2-mini-sq20.md](../models/inkling-2-mini-sq20.md) (previous: [../models/qwen3.8-27b-8bit.md](../models/qwen3.8-27b-8bit.md)).
> Origin: migrated from the dev harness's `qwen-serve` design; its pm2 apps `qwen-engine` `qwen-proxy` are now `local-llm-engine` `local-llm-proxy`.

## 1. Design decisions (dated; ⛔ do not silently change them)

| Date | Decision |
|---|---|
| 2026-10-21 | **Vision-capable** model (`mlx-community/Qwen3.8-27B-8bit`; no text-only 27B there); ⛔ never two 27B copies resident. Measured choice: `vlm-dflash2` (vision + speculative decoding) |
| 2026-10-21 | **One inference service, many callers** (work-side dev harness / Gideon): one key per caller, separate usage logs; prefix-cache isolation measured (§5) |
| 2026-10-21 | Allowlist = friday + server (.6) + rusty (.8), not the laptop; proxy rejects by source, plus a pf kernel layer (§9) |
| 2026-10-21 | The proxy **stores only hashes of caller keys**; ⛔ no code path prints a key |
| 2026-10-21 | Always resident, **no idle unloading**; embedding uses a small dedicated model loaded on demand ([embedding.md](embedding.md)) |
| 2026-10-22 | The laptop reaches the service **through server** via an on-demand SSH local forward ([client.md](client.md) §6) |
| 2026-10-22 | Context window 32K → 64K; ⛔ no KV quantization; no switch to MoE (data in the model profile doc) |
| 2026-10-25 | Models will change: model facts live only in the model profile and reach callers via `GET /v1/capabilities`; ⛔ callers never hard-code them (§7) |
| 2026-10-25 | Callers **must state a priority** on every call (old clients defaulted to their declared priority, and batch jobs jumped the background queue at interactive priority) |
| 2026-11-29 | Resident model switched to **Inkling-2-Mini SQ-20** (Strata `strata-inkling`, Metal; model files on an external volume), 27B removed; the caller contract is unchanged, the proxy translates thinking fields per the model profile (§3). Measurements and decision: [../models/inkling-2-mini-sq20.md](../models/inkling-2-mini-sq20.md) |
| 2026-11-29 | Strata auto-updates: minor versions upgrade automatically (when the engine is idle, health-checked afterwards, rolled back on failure), major versions require approval, results are sent as a DM ([operations.md](operations.md) §11; the only exception to "the engine is never restarted automatically") |
| 2026-12-05 | Resident model switched to **Qwen4-35B-A3B-oQ8e-mtp** (oMLX 0.8.5, M5 NAX Metal + PLE SSD offload + built-in MTP, `a8_prefill` forced off; model and caches all under `/Volumes/Models/omlx`); Strata software and its standby auto-update are kept ([../models/qwen4-35b-a3b-oq8e.md](../models/qwen4-35b-a3b-oq8e.md)) |

## 2. Topology

```
Callers (allowlisted hosts; local callers also use the LAN address -- the proxy only listens on lan_addr, 127.0.0.1 is refused)
  └─ http://<lan_addr>:<proxy_port>/v1/…      Authorization: Bearer <the caller's own key>    ← Deploy.base_url()
       └─ local-llm-proxy (pm2; serve/proxy.py)
            · source IP ∉ allowed_peers → 403 (pf is the second layer)
            · path class config.classify_path: open / forward / embed / deny (/admin/*, /metrics are always 403)
            · sha256(key) matches no caller hash → 401 (the forwarder holds no caller's plaintext key)
            · the request body's model is pinned to Deploy.served_model() (mlx-vlm unloads the resident model if it sees another model)
            · generation paths go through the scheduler serve/sched.py first (§4): the engine gets at most config.ENGINE_SLOTS at once, the rest queue in the proxy
            · swap in the engine key, pass through as is (streams flushed chunk by chunk); one usage-log line per request (§6)
            · /v1/embeddings ⛔ not sent to the engine: handled by an on-demand embedding worker (embedding.md)
            · /v1/web_search ⛔ not sent to the engine: search gate serve/websearch.py → ssh to SearXNG on the NAS (websearch.md)
            ├─ http://127.0.0.1:<engine_port>   local-llm-engine (pm2; execve's into the inference server, one resident copy)
            ├─ http://127.0.0.1:<embed_port>    embedding worker (spawned on demand by the proxy, not in pm2)
            └─ ssh <web_search.ssh> fixed script   SearXNG local to that host (deploy config web_search; not configured = 404)
```

- The engine / worker only listen on `config.ENGINE_HOST` (loopback); the proxy is the only thing reachable on the LAN.
- Why a proxy: the engines (mlx-vlm / mlx-dspark) support only **one** api key, while the service has several callers that need
  "one key each, separate logs, fair queueing".
- Scheduling only covers requests through the proxy: talking to the engine directly (only possible on the host via loopback) bypasses queueing / preemption.

## 3. How a request flows (rules in `serve/config.py` / deploy config; `serve/proxy.py` only executes them)

| Step | Rule | Result |
|---|---|---|
| Source | `config.peer_allowed` against `Deploy.allowed()` | not allowed → 403, logged under `denied/` |
| Path | `config.classify_path` (`OPEN_PATHS` / `FORWARD_PATHS` / `EMBED_PATHS` / `WEB_SEARCH_PATHS`) | anything else → 403 (`/admin*`, `/metrics`) or 404 |
| Open paths | `/healthz` answered by the proxy (§8); `/health` forwarded to the engine as is; `config.CAPABILITIES_PATH` answered by the proxy (§7) | no key needed, source allowlist still applies |
| Key | `config.presented_key` (`Authorization: Bearer` or `x-api-key`) → `config.caller_for_hash` | unrecognized → 401 |
| Embedding eligibility | the caller has an `embed` rule in the deploy config | none → 403; non-POST → 405; this proxy has no `embed_model` → 404 |
| Web search eligibility | the caller has a `web_search` rule in the deploy config; then the whole request goes to `websearch.Gate` ([websearch.md](websearch.md) §4) | none → 403; non-POST → 405; no `web_search` backend configured → 404 |
| Priority | header `config.PRIORITY_HEADER`, only values in `config.PRIORITIES`; absent = the caller's declared priority (`config.priority_of`) | unrecognized → 400 (⛔ never silently falls back to a default) |
| Queue budget | header `config.QUEUE_BUDGET_HEADER` (non-negative seconds, can only shorten this priority's queue limit) `config.queue_budget_of` | unrecognized → 400 |
| Request body | `Content-Length` required, limit `proxy.MAX_BODY` | chunked body → 411; too large → 413 |
| Scheduling | `config.GENERATION_PATHS` go through `sched.Scheduler.acquire` (§4); `/v1/models`, `count_tokens` are forwarded without taking a slot | 429 / 503 + `Retry-After` + machine-readable `reason` (§4.2) |
| Thinking fields | profile has `wire` (engine ignores caller-facing thinking fields, e.g. Strata) and path in `config.THINKING_WIRE_PATHS` → `models.engine_body` rewrites: off / none = engine "off", an effort = that effort, switch only = `wire.on_default`; unread fields and `chat_template_kwargs` thinking keys removed | caller contract unchanged; models without `wire` (27B) forwarded as is |
| Forward | swap in the engine key, pin model, strip hop-by-hop headers and `AUTH_HEADERS`; a write to the client blocked for `config.CLIENT_STALL_S` = treated as a client disconnect | status / headers / body passed through as is |
| Finish | the stream never reached its end marker while the client is still there → `proxy.cut_notice` decides whether to append an error event (§4.3) | one usage-log line |

- Every response is `Connection: close` (one request per connection, no keep-alive reuse).
- Engine unreachable → 503 (`Retry-After: config.ENGINE_DOWN_RETRY_AFTER_S`, `reason=engine_down`); ⛔ the proxy never invents answers for the engine nor retries for the caller.
- Client disconnects mid-way → the connection to the engine is closed (the engine cancels generation as a result).

## 4. Scheduling: how several callers share one engine (`serve/sched.py`)

**Why queue in the proxy**: with speculative decoding the engine runs batches serially (mlx-vlm 0.7.9 `generate/ar.py::BatchGenerator._next` admits no new prefill while the batch has sequences);
on day one a 17-token Gideon request waited behind an 8.9K-token work request (44.6s / 93.4s / 143.5s). Once inside the engine's queue a request cannot be reordered or reclaimed ⇒ **the engine gets at most
`config.ENGINE_SLOTS` requests; the rest queue in the proxy**; the engine is started with the same number (mlx-vlm `--max-num-seqs`, `engines/mlx_vlm.py`).

### 4.1 Rules (all pure functions, locked by `tests/test_sched.py`)

| Rule | Where |
|---|---|
| Three priorities: interactive (someone is waiting and it's short) → background (nobody watching, but a workflow waits on each turn: agent sessions) → batch (throughput work: bulk summaries, shadow replays); earlier ones are admitted first | `config.PRIORITIES` / `config.PRIORITY_HEADER`; no header = deploy config `callers.<name>.default_priority` |
| Per-caller quota: running + queued at the limit → immediate 429 (one caller saturating only saturates itself) | `sched.over_cap` / deploy config `callers.<name>.max_pending` |
| Who gets a free slot: priority first; within a priority, **round-robin** (the caller admitted least recently goes first, never-admitted callers before all); FIFO within a caller | `sched.pick_next` |
| Queue limit: not admitted in time → 503; callers can only shorten it via the header, never extend it | `config.QUEUE_WAIT_MAX_S` / `config.QUEUE_BUDGET_HEADER` |
| `Retry-After` on rejection: estimated time until everything ahead finishes (running remainder + queued ahead, at each priority's per-request hold estimate: initial value + moving average), placed after times already promised to the same priority, clamped and jittered ⇒ simultaneous rejections come back staggered; background / batch are also capped at their starvation-threshold moment (may go below the floor) | `sched.eta_s` / `sched.stagger_eta` / `sched.retry_after_estimate` / `config.RETRY_AFTER_S` / `config.RETRY_AFTER_MAX_S` / `config.RETRY_AFTER_JITTER` / `config.EST_HOLD_S` / `config.HOLD_EWMA_ALPHA` |
| Several requests expiring at the same instant finish together in queue order (not in whichever thread wakes first) | `Scheduler._expire` |
| Preemption: slots full and a higher priority is waiting → cut the engine connection of a running **lower-priority, streaming, unprotected** request (interactive preempts background / batch, background preempts batch, never within the same priority; lowest priority first, latest-started within a priority); the engine cancels immediately. Non-streaming requests cannot be preempted (the engine does not watch the connection for non-streaming) | `sched.can_preempt` / `sched.preemptions` / `config.PREEMPTED_RETRY_AFTER_S` |
| **Starved waiters can preempt** any running non-interactive streaming request **across priorities** (interactive, non-streaming, protected: untouchable), one at a time per pair. The freed slot **goes to the request it was freed for** (⛔ no re-pick: the preempted pair's queued siblings would "become starved" and cut in). The preempted pair gets a debt: while in debt its admitted requests are `shielded` from starved preemption until done (normal priority preemption still applies); the debt clears when a shielded request completes, runs max(wasted time, `config.BG_STARVATION_S`), the pair is quiet for `config.BG_DEMAND_GAP_S`, or `config.SLOT_HELD_HARD_S` is hit | `sched.preemptions` / `sched.can_preempt_hungry` / `Ticket.shielded` |
| Background / batch pause briefly after getting a slot; if a priority that could preempt them arrives meanwhile they yield (503) without entering the engine -- prevents being batched into the same prefill as the preemptor | `config.BACKGROUND_SETTLE_S` |
| Starvation guard (background and batch, per "caller × priority"): the clock starts when the demand episode **began waiting** (⛔ not at preemption: under constant higher-priority load it is never admitted, so never preempted); a running request = being served; preemption does not reset the clock; after the limit without completing one request → placed ahead of interactive and admitted once (preempting if needed), non-preemptable, clock reset on completion; a gap without arrivals ends the episode | `sched.demand_update` / `sched.starved` / `config.BG_STARVATION_S` / `config.BG_DEMAND_GAP_S` |
| Crossing the threshold while queued → re-pick immediately; a rejected background / batch `Retry-After` is no later than the episode's threshold moment (unless the pair has a request running) ⇒ it returns exactly when eligible to preempt | `Scheduler.acquire` / `sched.come_back_by` |
| Client leaves while queued → dequeued (`gone`, usage log status 499), no engine time wasted | `sched.acquire(client_gone=…)` |
| Connected client that never reads: a write blocked past the limit → treated as a disconnect (cut the engine connection, free the slot) | `config.CLIENT_STALL_S` |

- ⚠ **Interactive requests never preempt each other**: while a long interactive request runs, other interactive requests can only queue up to the limit and get a 503 -- interactive is only for "someone is waiting, and it's short".
  Agent sessions and experimental probes use background; one-after-another throughput work like bulk summaries / shadow replays uses batch (observed: a 13K-token interactive probe blocked real Gideon traffic into 503s).
- Live view: `body.queue` of `bin/local-llm health --json --config <deploy config>` (§8); after the fact: `bin/local-llm serve sched-log --config <deploy config> --minutes 60` (§6).
- **Why starved waiters can preempt** (2026-12-02: a "work/batch starving" alert for 11 minutes; pitfall card `docs/pitfalls/serve/starved-waiter-must-be-able-to-preempt.md`):
  starved waiters used to only wait for a free slot. Gideon's background streams held the slot 7–10 minutes each; batch requests hit `config.QUEUE_WAIT_MAX_S`, got a 503 and were outside
  waiting out `Retry-After` when the slot freed, so the next background request went straight in. Also, the long stream's own pair was judged "starving" and became non-preemptable ⇒ now "running = being served".
  (Side effect, by design: interactive can now preempt a long-running background stream.)
- **No cap / split for long background requests** (same evaluation): ① the proxy cannot pause and resume a generation -- preemption is cancellation, and a hard time cut means long work never finishes.
  ② With starved preemption, an **unshielded** background / batch stream blocks nobody for more than `config.BG_STARVATION_S` plus a round trip. ③ Interactive, non-streaming, protected and
  debt-shielded requests can still block; the debt case is worst (a whole long catch-up request, ~10 minutes for Gideon's kind). Deliberate trade-off: no shield = a long job is preempted every
  starvation window and never finishes (a livelock found in review); shield = others wait at most one whole request. ④ The guard is per "caller × priority", not per request (the proxy cannot
  recognize retries: clients change the seed) ⇒ **callers should split ten-minute-scale background requests** (e.g. Gideon's `agent.gmail-watch`, 598s / 464s) into tens of seconds each.
  The "stuck" alert still caps at `config.SLOT_HELD_HARD_S` (§12).
- **Why a batch priority exists** (2026-10-25): with agent sessions and bulk summaries both at background, each batch request held the only slot for 40–60s and agent turns timed out in the queue or were
  preempted until sessions ended ([agent.md](agent.md) §5.3). Batch ranks after background and is preemptable by it ⇒ agent turns get a slot right away; batch comes back per `Retry-After` and the
  starvation guard keeps it from being crowded out. Alternatives (a separate agent caller + longer retries / widening the queue limit by `sched.eta_s`) only made agents more patient; only a new priority makes
  "agents before batch" a scheduling rule.

### 4.2 Machine-readable reasons for rejection / cuts (`reason` in the error body; `config.REASONS`)

| `reason` | Status | When | Client `stop_reason` (`client/core.py::_REASON_STOP`) |
|---|---|---|---|
| `queue_full` (`config.REASON_QUEUE_FULL`) | 429 | this caller already has `max_pending` outstanding | `queue_full` |
| `queue_timeout` | 503 | not admitted before the queue limit | `unavailable` |
| `preempted` | 503 / error in stream | a background / batch streaming request was preempted by a higher priority or yielded to a starved waiter (§4.1; before response headers = 503; after output started = one error event in the stream) | `preempted` |
| `restarting` | 503 / error in stream | the proxy is shutting down (code reload restart, §4.4) | `unavailable` |
| `engine_down` | 503 | engine unreachable (restarting / cold loading) | `unavailable` |
| `engine_cut` | error in stream | the engine disconnected before the stream ended (restart / crash) | `unavailable` |
| `rate_limited` / `search_failed` / `search_inconclusive` | 429 / 502 / 502 | web search only: rate limit hit / backend broken / no results with engine failures ([websearch.md](websearch.md) §4) | `queue_full` / `error` / `error` (mapping in `_REASON_STOP`; `WebSearchResult` itself has no stop reason, see `failure`) |

### 4.3 Error envelopes (`proxy.busy_error_body` / `proxy.stream_error_event` / `proxy.client_message`)

- OpenAI-style paths: `{"error": {"message", "type": "rate_limit_error" or "overloaded_error", "code": <status>, "retry_after": <seconds>, "reason"}}`;
  Anthropic-style paths (`config.ANTHROPIC_PATHS`): `{"type": "error", "error": {"type", "message", "retry_after", "reason"}}` (no `code`).
  Both also carry a `Retry-After` header (seconds).
- Cut after the stream started: first an empty event boundary, then an OpenAI-style `data: {"error": {…}}` or Anthropic-style `event: error` + `data: …`, **without**
  `[DONE]`; clients treat it as a 503. If the stream's last event is already an error (reported by the engine) → nothing is appended (`proxy.stream_errored`).
  A normal finish means a **whole line** equals an end marker (`_internal/sse.py::STREAM_END_LINES`, the same rule the Pi relay uses: `_internal/sse.stream_finished` /
  `stream_errored`; ⛔ no substring matching: `[DONE]` can appear in the answer text; pitfall card `docs/pitfalls/internal/sse-eof-before-end-marker-is-a-transport-failure.md`).
- `message` = a generic English marker + status + retry delay + the reason, e.g. `overloaded (HTTP 503, retry after 10s): preempted by a higher priority (interactive) request (yielded)` (yielding to a starved waiter: `yielded to starved work/batch (starvation guard: …)`;
  source strings `sched.PREEMPT_WHY` / `sched.PREEMPT_HUNGRY_WHY`).
  Why: many agent clients decide retryability from the **message text** alone (measured: Pi 1.4.0 `pi-ai/utils/retry.js::isRetryableAssistantError`); a message without the English marker was judged
  non-retryable and the whole session ended in error (hit on 2026-10-22). `local_llm.client` only looks at `reason` / `code` / `retry_after` and is unaffected.
- Non-SSE responses (non-streaming, with Content-Length) get nothing appended when cut: a short body already tells the caller the transport broke.

### 4.4 Graceful shutdown (`proxy.drain`; same path for SIGINT / SIGTERM)

Close the listener (new connections refused; callers back off as "unreachable") → queued requests get 503 immediately (`sched.CLOSED`, `reason=restarting`) → in-flight requests get up to
`config.PROXY_DRAIN_S` more → those still running are cut with a 503 (an error event in the stream / a 503 response if headers were not sent yet), all with `config.RESTART_RETRY_AFTER_S` →
then up to `config.PROXY_CUT_GRACE_S` for the notices to be written. ⛔ `PROXY_DRAIN_S + PROXY_CUT_GRACE_S` must be less than pm2's `kill_timeout` for the proxy
(`deploy/<host>/ecosystem.config.js`; otherwise pm2 SIGKILLs first and no notice is written; locked by `tests/test_deploy_files.py`).
The last stderr line prints counts `{"queued_closed", "in_flight", "finished_in_drain", "cut", "left"}`.

## 5. Prefix cache: no leakage between callers (measured)

`bin/local-llm serve isolation-probe --config <deploy config>` (logic in `serve/isolation.py`): A sends a long shared prefix + a random passphrase (A's answer should repeat the passphrase,
proving the request itself works); B uses **the same prefix** to fish for it, forking just before the passphrase; B's answer ⛔ must not contain the passphrase. A / B are two probe callers in the deploy config
(`probe: true`; keys freshly generated, only hashes written, deleted after the run; ⛔ never touches real caller keys).

Measured 2026-10-21 on friday (A ≈14.3K-token shared prefix; B used the gideon key in round one, then retested with a temporary caller, same result):

| Profile | B fishing: cache hit · first token | B fork: cache hit · first token | B got A's passphrase? |
|---|---|---|---|
| `dspark-dflash2` (prefix cache, checkpoint 8192) | 8,192 tok · 15.6s | 14,313 tok · 0.34s | no |
| `vlm-dflash2` (APC, memory only) | 0 · 35.5s | 12,288 tok · 5.6s | no |
| `vlm-dflash2` (APC off) | 0 | 0 | no (no cache, nothing to leak) |

- Both engines' prefix caches **were genuinely hit by the other caller**, and **no content leaked**: the prefix cache reuses KV only for an identical token prefix; a hit only saves prefill,
  and B gets exactly the answer "its own token sequence should get".
- mlx-vlm's APC is off by default and by default **writes** KV blocks to disk ⇒ `engines/mlx_vlm.py` sets `APC_ENABLED=1` + `APC_DISK_ENABLED=0` explicitly
  (⛔ data derived from caller prompts must not hit disk; `models.Apc.disk_enabled` is always False).
- What remains is a **timing side channel**: a faster first token reveals "someone sent this prefix recently", not the content. All callers share one owner ⇒ acceptable:
  **the prefix cache stays on, slots are not partitioned** (off = every chat turn re-prefills, ~25–30s for 11K tokens). For untrusted callers, a per-caller prefix before the system prompt would close it.
- ⚠ This 27B uses hybrid attention, so APC only stores **whole snapshots** for it; the snapshot count / memory cap is the real hit-rate lever (values and per-profile measurements in
  `models/qwen3_8_27b_8bit.py::APC`, explained in [../models/qwen3.8-27b-8bit.md](../models/qwen3.8-27b-8bit.md)).

## 6. Usage log (per caller; `serve/usage.py`)

- Location: `<deploy config usage_dir>/usage/<caller>/<YYYY-MM-DD>.jsonl` (one line per request) + `denied/<YYYY-MM-DD>.jsonl` (rejections: source IP / method /
  path / status / reason, ⛔ never the key). Kept for `config.USAGE_KEEP_DAYS` days (older files deleted at proxy start and on the first write each day).
- Keys per line: `ts, caller, method, path, status, duration_ms, ttfb_ms, stream, model, req_bytes, resp_bytes, client_disconnected,
  priority, queue, queue_wait_ms, prompt_tokens, completion_tokens, cached_tokens, accept_len, engine_decode_tps[, error]` (`usage.record`).
  - `priority` / `queue` / `queue_wait_ms` = the priority assigned by the scheduler, the outcome (`sched.OUTCOMES`: admitted / full / timeout / gone / preempted / closed),
    and time spent queued in the proxy; all three are null for paths that take no slot. `ttfb_ms` / `duration_ms` are measured from arrival at the proxy and **include** queueing.
  - On `queue=gone` lines `status` is a proxy-recorded 499 (the client left while queued; nobody received a response).
  - `model` = what the caller wrote in the request body (for debugging; `local_llm.client` writes `local_llm/<purpose>`); embedding lines are `embed:<model>:<query or batch>`;
    web search lines are `web_search:<purpose>` (`queue` = queue outcome or `rate_limited`; ⛔ queries / results are not logged, [websearch.md](websearch.md) §4).
  - Numbers that are unavailable are null (⛔ never 0: a summary would read 0 as "used no tokens"). Token extraction: `usage.extract` (OpenAI non-streaming / last streaming chunk / Anthropic / mlx-dspark's `x_mlx_dspark`).
- **Scheduler events** (since 0.8.0; `usage.SchedLog`): `<usage_dir>/sched/<YYYY-MM-DD>.jsonl`, one line per event -- `admit` (queue time, protected / shielded) / `release` (hold time, completed or not) /
  `preempt` (hold time, by whom, starvation or not) / `timeout` (queue time, retry delay) / `gone` / `starve_start` / `starve_end` (`admitted` / `served` / `quiet`). Keys: `ts` (UTC ms), `event`, `caller`,
  `priority`, `seq` (a request's `admit` pairs with its `release` **or** `preempt`; `preempt` also carries the preemptor's `by_seq`) + per-event seconds; full set `sched.EVENTS`. ⛔ No bodies.
  Starvation start / end and starvation preemptions also go to the proxy's stderr. Events are enqueued under the scheduler lock and written by another thread (⛔ no file writes under the lock); retention as the usage log.
  Read back: `bin/local-llm serve sched-log --config <deploy config> --minutes 60 [--json]`.
- ⛔ No bodies are ever logged (prompts / answers / images). Why it lives on the host and not in any caller's database: callers (work / home) never write into each other's stores;
  each caller writes its own authoritative receipts (the client's `on_record` callback, [client.md](client.md) §2).
- Summary: `bin/local-llm serve usage --config <deploy config> --days 7 --json` (per caller: requests / failures / tokens / duration / unknown-usage count /
  queue p95 / immediate rejections (including the web search limit `rate_limited`) / preemptions; `usage.summarize`). Web search lines have no tokens ⇒ counted as "unknown usage",
  and their queue time is included in queue p95 (it is the search gate's queue, not the engine's).

## 7. Service capabilities: `GET /v1/capabilities` (`serve/capabilities.py::build`)

No key needed (public facts only), source allowlist still applies. All model facts and protocol constants a caller needs are **in one place**; ⛔ callers never hard-code them.

```json
{"api_version": 1, "server_version": "<local_llm.__version__>",
 "model": {"id": "...", "context_window": 0, "vision": true, "speculative": true, "engine_profile": "...",
           "thinking": {"switch_field": "...", "effort_field": "...", "efforts": ["..."],
                        "effort_implies_on": true, "default_on": false, "ignored_fields": ["..."]},
           "caveats": ["..."]},
 "priorities": ["interactive", "background"], "priority_header": "...", "queue_budget_header": "...",
 "queue_wait_max_s": {"interactive": 0, "background": 0}, "engine_slots": 1, "reasons": ["..."],
 "embed": null, "web_search": null}
```

- All values come from the model profile / current engine profile / `serve/config.py` (the 0 / "..." above are placeholders). `vision` is per **engine profile** (the mlx-dspark profile cannot see images
  even if the model can). `embed` is present when the deploy config declares `embed_model`: `{"model","dim","mrl","max_inputs","max_chars","max_tokens","priorities",
  "priority_header","input_types"}`; `input_types` lists **every** name the service knows -- which ones a given caller may use is in deploy config `callers.<name>.embed`.
  `web_search` is present when the deploy config has a `web_search` backend: `{"path","max_query_chars","max_results","max_snippet_chars","max_url_chars",
  "timeout_s","queue_wait_max_s"}` ([websearch.md](websearch.md) §4; where the backend is and the rate limit ⛔ do not appear here).
- Shape version `capabilities.API_VERSION`: changing the meaning of an existing field / removing a field → +1 (adding fields does not); clients only accept `client/capabilities.py::SUPPORTED_API_VERSIONS`,
  otherwise → `incompatible_server`.
- ⚠ The proxy reads the deploy config and model profile **at startup**: after changing `engine_profile` / a model profile, restart the proxy so the capabilities endpoint follows (§10).
- CLI view (as parsed by the client): `bin/local-llm capabilities --base-url http://10.0.0.9:18080/v1 --json`.

## 8. Health probe: `GET /healthz` (answered by the proxy, no key)

200 = proxy and engine healthy; 503 = proxy up, engine unhealthy. Shape:

```json
{"ok": true, "proxy": "ok", "engine": {"reachable": true, "http": 200, "ok": true, "status": "...", "model": "...", "mode": null},
 "profile": "<engine profile>", "model": "<model id>", "callers": {"<caller>": true},
 "queue": {"slots": 1, "est_hold_s": {}, "bg_waiting_s": {}, "starved": [], "running": [], "waiting": {}},
 "uptime_s": 0, "embed": {"model": "...", "running": false, "spawns": 0, "last_error": "", "queue": {}},
 "web_search": {"slots": 1, "queue": {}, "searches_last_hour": 0, "last_ok_age_s": null, "last_error": null}}
```

- `callers` = whether each real caller's hash is present (probes not listed). `queue` = `Scheduler.snapshot()`: running requests (priority, preemptable, `protected` / `shielded`, duration), queued ones,
  `bg_waiting_s`, `starved`, `est_hold_s` per priority. ⛔ No bodies.
- `web_search` (`websearch.Gate.status`, if configured): queue, searches in the last hour, last success / failure; ⛔ **no live search**, no queries, no backend location ([websearch.md](websearch.md) §4).
- `embed` (if configured): whether the spawned worker is alive + its state at the last request; ⛔ **no live worker query** (chaining calls would make the prober time out first).
- The proxy queries the engine before answering (timeout `config.ENGINE_HEALTH_TIMEOUT_S`) ⇒ probers need a clearly longer timeout (`health.probe_timeout_s()`); with equal timeouts "engine down"
  reads as "proxy unreachable" (the cause of the 2026-10-21 pf misread). Manual probes: `curl -m 20`.
- `/health` is the engine's own response (status fields only), also keyless.

## 9. Two allowlist layers: proxy + pf

- The proxy rejects by deploy config `allowed_peers` (user space; works even when pf is not installed / disabled); pf is the kernel layer (the macOS application firewall allows by program, not by source IP).
- The pf rules are rendered by `serve/pf.py` and installed by the owner with sudo (baseline → install → post-install self-check → on failure keep evidence + auto-revert); install / revert / verify commands and
  the postmortem of the 2026-10-21 first version that took the whole service down are in [operations.md](operations.md) §4 and the `serve/pf.py` header.
- Measured 2026-10-21: laptop (.160) → 403; server (.6) `/healthz` 200, no key 401, `/admin/load` 403; rusty (.8) 200 from ssh, pm2 and launchd processes alike.
  With pf installed, non-allowlisted hosts are **dropped** (connect timeout, no 403) ⇒ the client picks the route by host name first (`client/reach.py`).

## 10. Bring up / switch profile / restart / tear down (on the host; friday's deploy config is `deploy/friday/serve.json`)

```bash
cd ~/Work/Auto/local_llm
bin/local-llm serve keys status --config deploy/friday/serve.json      # engine key + every caller hash present → rc 0 (on a new host run keys init first, see operations.md §2)
pm2 start deploy/friday/ecosystem.config.js && pm2 save                # two apps: local-llm-engine / local-llm-proxy
bin/local-llm health --config deploy/friday/serve.json                  # OK when proxy and engine are up (503 during the ~40–50s cold load)
bin/local-llm serve check --config deploy/friday/serve.json            # [local-llm] OK … (PENDING while a first-time handover key has not been collected)
```

- **pm2 declaration**: `deploy/<host>/ecosystem.config.js` generates two apps from the sibling `serve.json` (interpreter = `python` key, cwd = `repo_dir`, `LOCAL_LLM_DEPLOY` = this config).
  engine: `bin/local-llm serve engine` `execve`s into the inference server; proxy: `bin/local-llm serve proxy`, pure repo code, restarts in ~1 second.
- **Code update**: `pm2 restart local-llm-proxy` (drain in §4.4). The engine is **not restarted on code updates** (⛔ never hook `local-llm-engine` into "restart on new commit" automation:
  each reload re-reads 28GB of weights and cuts in-flight generations). When new code changes engine argv / env settings, `serve check` reports `<engine>[argv]` / `<engine>[settings]` PENDING + the
  restart command -- run `pm2 restart local-llm-engine` at an idle moment (oMLX renames its process via `setproctitle`; the check verifies `omlx-server` + 8 non-sensitive fields of `<base_path>/settings.json` + `model_settings.json`, and with a `strata` block that `<engine>-update` is registered in pm2 or launchd).
- **Switch profile** (`engine_profile`) / change a model profile: edit `deploy/<host>/serve.json` or `models/<model>.py` → `pm2 restart local-llm-engine local-llm-proxy`
  (the engine starts per the new declaration; the proxy must reload so `/v1/capabilities` and the `/healthz` profile follow). ⛔ No need to stop first: there is only ever one engine process,
  pm2 restart stops then starts. Cold load takes ~40–50s, during which callers get 503 (`reason=engine_down`).
- **Benchmarks / A/B**: `pm2 stop local-llm-engine`, then `bin/local-llm serve bench …` (refuses with rc 3 if the port is taken), then `pm2 start local-llm-engine` ([operations.md](operations.md) §5).
- **Tear down**: `pm2 delete local-llm-engine local-llm-proxy && pm2 save`; pf in [operations.md](operations.md) §4.
- **When the resident profile is Strata**: engine = Strata's Python server + a `strata-inkling` child process (`engines/strata_inkling.py`; `serve engine` writes the run config on the fly);
  plus a cron app `local-llm-engine-update` for auto-updates ([operations.md](operations.md) §11). ⚠ On friday's 64GB two generation models cannot be in memory at once
  (measured 2026-11-29: loading a second one swapped 4GB within 7 seconds, [../models/inkling-2-mini-sq20.md](../models/inkling-2-mini-sq20.md) §3.2) ⇒ switching / comparing requires stopping the resident one.
- **Migrating from the harness's `qwen-engine` / `qwen-proxy`** (one-time, needs an agreed time window): see [operations.md](operations.md) §7.

## 11. Measurements

### 11.1 Fair scheduling (2026-10-21 friday, resident profile vlm-dflash2; predecessor of `serve fairness-probe`)

Method: a temporary loopback proxy with two temporary keys in front of the resident engine; 2 background streaming requests (~13K tokens each, random openings so no cache hits; resent when preempted / done)
for 4 minutes, while a Gideon-like foreground sends a 17-token non-streaming request every ~8 seconds.

| Round | Foreground (all 200) | Background | Notes |
|---|---|---|---|
| Before the fix (day-one traffic) | 44.6s / 93.4s / 143.5s, one 503 | — | waited behind a long work-side request |
| Round 1 (fixed 8s interval) | 18: p50 5.4s, p95 **58.0s** | 26: preempted 14, rejected 11, completed 1 | a just-admitted background request shared a prefill batch with the short one (left-padded to 13K, 57s) → added `BACKGROUND_SETTLE_S` + `--max-num-seqs` |
| Round 2 (settle; interval randomized 0.5–1.5×) | 33: p50 **2.8s**, p95 **4.76s** | 35: preempted 28, rejected 6, completed 1 | remaining wait = the preempted request finishing its current prefill chunk |

- The foreground interval is randomized: a fixed interval phase-locks with the engine's prefill chunk time and measures only the worst case (`fairprobe.run_load`).
- The remaining wait comes from the prefill chunk size ⇒ after a 2026-10-22 A/B the chunk size was reduced (`models/qwen3_8_27b_8bit.py::PREFILL_STEP_SIZE`; same probe for 120s, foreground p95
  2048 → 4.87s, 1024 → 2.81s, 512 → 1.71s; long-input prefill speed changed within noise).
- Pass line `fairprobe.FG_P95_TARGET_S` (⛔ do not tie it to `config.QUEUE_WAIT_MAX_S`: that is a separate tunable, and tuning it would silently loosen acceptance).

### 11.2 Host memory: resident engine + 2 dev pods working at once (2026-10-21 friday 64GB)

~21 minutes, 571 samples at 2s: `vlm-dflash2` serving real summarization through the proxy (two callers) while one pod ran a full vitest and another codegen + full tsc.

| Item | Measured |
|---|---|
| Lowest available system memory (memory-pressure ratio × total) | 20.5 GB |
| swap | zero growth |
| macOS memory compressor peak | 8.5 GB |
| Engine `phys_footprint` | 38.3 GB (peak 38.8 GB; 32K window and engine-default APC at the time) |
| Peak combined RSS of the two pods | 15.1 GB |
| Decode under load | 15.3–15.8 tok/s (idle 16.7–17.7, ~10% slower) |

⚠ Later, 8 APC snapshots / 12GB + a 64K window pushed the engine peak to the current profile's `peak_gb` (model profile); the host's pod count / memory budget is deducted from that by the consumer (the dev harness's memory budget table).

## 12. Known limits

- **Failures are never silent, but alerting belongs to the operator**: this repo only produces verdicts (`serve check --tick`, [operations.md](operations.md) §6); the failure gate and DMs are the operator's.
  A "stuck" request / persistent starvation goes through the same gate (⛔ alert only, no automatic cut). "Stuck": for streams, time since the last engine bytes (`health.stall_alert_s(window)`; snapshot
  `running[].idle_s`) plus a hard cap `config.SLOT_HELD_HARD_S`; non-streaming requests are judged by hold time only, `config.SLOT_HELD_ALERT_S` (a legitimate ~64K-in / 8192-out agent request takes ~870s).
  Many 429 / 503s alone do **not** alert: that is designed back-pressure.
- One request per connection, body limit `proxy.MAX_BODY` (enough for base64 images), no chunked bodies.
- Engine down → 503, no retry (the caller's job); proxy down → pm2 restarts it; bind fails before the interface is up → rc 3 → pm2 retries.
- During a proxy restart, in-flight / queued requests get 503 + Retry-After (§4.4); new connections are refused until the new process is up.
- Engine protocol gaps (mlx-vlm 0.7.9; not fixed in 0.7.10): streaming tool parsing crashes on union-typed parameters (`["integer","null"]`); `/v1/responses` drops `type:"custom"` tools
  ⇒ tool parameters use only string / integer / boolean ([agent.md](agent.md) §6).
