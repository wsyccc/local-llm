# Embedding design: same proxy, loaded on demand, not resident (`serve/embedgate.py` + `serve/embedworker.py`)

> **Who reads this**: callers of `/v1/embeddings`; anyone installing / swapping the embedding model on the host or changing the yield rules.
> **All rules live in code** (code names relative to `src/local_llm/`): protocol constants in the `EMBED_*` section of `serve/config.py`; admission `serve/embedgate.py::admission`;
> OpenAI request / response `embedgate.openai_request` / `openai_response`; the worker `serve/embedworker.py`; model facts `models/qwen3_embedding_0_6b.py`;
> which `input_type`s each caller may use → deploy config `callers.<name>.embed` ([deploy-config.md](deploy-config.md) §4.1). Client: [client.md](client.md) §7.
> Origin: the embedding-service half of the dev harness's `docs/design/session-vectors.md` and the embedding row of `qwen-serve.md` §2.1;
> the "semantic search over work sessions" application (chunking, vector tables, the indexing tick, fused retrieval) stays in the dev harness.

## 1. Design decisions and model choice

- 2026-10-21: use a **dedicated small embedding model**, ⛔ not the generation model; **loaded on demand, not resident**; reuse the generation service's auth proxy / allowlist, ⛔ no separate bare port.
- 2026-10-21 A/B picked **`Qwen/Qwen3-Embedding-0.6B`, 1024 dims** (deploy config `embed_model` = `qwen3-embedding-0.6b`): on 98 real retrieval questions,
  with verbatim matches removed, hit@10 0.775 vs `bge-m3` 0.500, MRR@10 0.514 vs 0.347; the biggest gap was "find past debugging by error description" (0.817 vs 0.467).
  `bge-m3` encodes 2.8× faster, but that only affects the first full index; queries take tens of milliseconds either way. Full tables and truncation length / dimension truncation / memory measurements: [../models/qwen3-embedding-0.6b.md](../models/qwen3-embedding-0.6b.md).
- Adding / swapping a model: `models/<name>.py` + one line in `models.EMBED_MODELS` → deploy config `embed_model` → `pm2 restart local-llm-proxy` (the next worker cold start uses the new model).
  A dimension change invalidates every vector callers have stored and must go into `CHANGELOG.md`.

## 2. Topology and worker lifecycle

```
Callers (allowlisted hosts)
  └─ POST http://<lan_addr>:<proxy_port>/v1/embeddings   Bearer <the caller's own key>   X-Embed-Priority: query | batch
       └─ local-llm-proxy (same process, same allowlist; only callers with an embed rule in the deploy config)
            · OpenAI-format request / response (embedgate.openai_request / openai_response)
            · goes through embedding's own scheduler first (one slot = one batch on the GPU at a time; queries before batch, round-robin across callers)
            · embedgate.admission: batch yields to generation / heavy host work / memory (429); model does not fit (503)
            · worker not running → spawn → wait for readiness → forward
            └─ embedworker (separate venv, listens only on 127.0.0.1:<embed_port>; sentence-transformers, fp16 / MPS)
```

- **No new port on the LAN**: the worker listens only on loopback; the proxy is the only entry (`config.EMBED_PATHS`, ⛔ never forwarded to the generation engine).
- **Spawn**: when the first admitted request arrives and no worker recognizing the engine key is on the port → `embedgate.worker_argv`: `<embed_venv>/bin/python -I …/embedworker.py --model … --port <embed_port> …`
  (`-I`: ignores `PYTHON*` env and keeps cwd out of sys.path; the worker inserts the package directory itself and imports only the stdlib + this package's `config` / `models` + torch / sentence-transformers).
  key = the engine key, passed via env `config.EMBED_WORKER_KEY_ENV` (not visible in ps; the worker removes it from env after reading); `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` (never downloads from the network).
  Waits for `/health` readiness at most `config.EMBED_START_TIMEOUT_S`; fails to start → 503 + reason, and the just-spawned child is reaped by handle (⛔ never killed by name).
- **Load failure** → worker exits with code 3, reason in the `[local-llm-embed]` lines of the proxy's pm2 log; no respawn within `config.EMBED_RESPAWN_BACKOFF_S` afterwards (straight 503 + the last reason;
  ⛔ don't make every query wait for another failed load).
- **Exit**: no requests for `config.EMBED_IDLE_S` → exits on its own (memory goes back to the host); the parent (proxy) is gone → exits too (no orphan holding the port). The proxy never kills it.
- The worker encodes **serially** (one lock) and the proxy forwards serially; vectors are always L2-normalized (cosine = dot product); it encodes one warmup item at startup (so the first batch's graph compilation is not charged to a real request).
- The `embed` field of `/healthz` only reports whether the worker spawned by this proxy is alive, how many times it was spawned, the last failure reason, and the worker state seen at the last request (pid / idle time / memory);
  ⛔ it never queries the worker live ([serve.md](serve.md) §8).

## 3. Interface contract (OpenAI embeddings spec + two extensions)

Request (`POST /v1/embeddings`; with `Authorization: Bearer <key>`; optional header `config.EMBED_PRIORITY_HEADER`):

```json
{"input": "text" , "model": "<anything, ignored>", "encoding_format": "float", "dimensions": 512, "input_type": "document"}
```

| Field | Rule (`embedgate.openai_request` / `embedworker.check_request`) |
|---|---|
| `input` | a string or an array of strings, non-empty; ⛔ no token arrays (the tokenizer is not the caller's business). At most `config.EMBED_MAX_INPUTS` items per call, each at most `config.EMBED_MAX_CHARS` characters; anything beyond `config.EMBED_MAX_TOKENS` tokens is truncated (`x_embed.truncated` in the response reports how many items were cut) |
| `model` / `user` | ignored (the model is set by the deploy config; callers cannot choose) |
| `encoding_format` | `float` (when absent) or `base64` (each vector packed as little-endian float32, then base64; the official OpenAI SDK asks for this by default); anything else → 400 |
| `dimensions` | optional; only for MRL models (`EmbedModel.mrl`): keep the first N dims, then renormalize; other models → 400 |
| `input_type` (extension) | must be one of this caller's deploy config `embed.input_types`; absent = its `embed.default`, and if that is empty it must be stated (⛔ no fallback). `query` prepends the model's built-in query instruction (`EmbedModel.query_prompt`), `document` prepends `doc_prompt` (empty for the current model = encoded as is); ⛔ callers must not prepend these themselves |
| Header `X-Embed-Priority` | `batch` = bulk indexing (may be told to yield); absent / unrecognized = `query` (interactive query) (`embedgate.priority_of`) |

- ⚠ The current model's built-in query instruction was written for "retrieving engineering sessions" (`models/qwen3_embedding_0_6b.py::QUERY_PROMPT`), so only callers that declare `query` get it.
  Other callers wanting instruction-aware queries: put `Instruct: <your task>\nQuery: <query>` into the text and use `input_type` `document` (or omit it if their fallback is `document`).
  Passing `query` without being eligible → 400, and the message says exactly this.
- The `embed` field of `GET /v1/capabilities` gives the model name / dimensions / MRL or not / the three limits / priority names and header / every `input_type` name the service knows ([serve.md](serve.md) §7).

Response (200):

```json
{"object": "list", "model": "<server model name>",
 "data": [{"object": "embedding", "index": 0, "embedding": [0.01]}],
 "usage": {"prompt_tokens": 0, "total_tokens": 0},
 "x_embed": {"dim": 1024, "truncated": 0, "duration_ms": 0}}
```

| Status | When |
|---|---|
| 400 | bad request body (table above) |
| 401 | key not recognized |
| 403 | source not allowlisted / this caller has no `embed` rule |
| 404 | this proxy has no `embed_model` configured |
| 405 | not a POST |
| 429 | this caller's outstanding embedding requests reached `embed.max_pending` (`reason=queue_full`) / a batch was told to yield (`type=embed_deferred`) -- both with `Retry-After` |
| 503 | queued longer than `config.EMBED_QUEUE_WAIT_MAX_S` / the model does not fit on the host / the worker failed to start or just failed / the worker dropped mid-request -- with `Retry-After` (except "model does not fit": that is a configuration problem) |

⛔ The proxy never retries for the caller: yielding means 429 + `Retry-After`; whether and how long to wait is up to the caller (the client does not wait for `batch` either, [client.md](client.md) §7).

## 4. Queueing and yielding

**Queueing**: embedding reuses the generation scheduler (`sched.Scheduler`, one slot): queries use the interactive priority, batch uses background (`config.EMBED_SCHED_PRIORITY`) ⇒ queries go ahead of batch,
round-robin across callers within a priority; ⛔ no preemption. Queue limit / Retry-After floor and cap / slot-hold estimate each have their own set (`config.EMBED_QUEUE_WAIT_MAX_S` / `EMBED_RETRY_AFTER_S` /
`EMBED_RETRY_AFTER_MAX_S` / `EMBED_EST_HOLD_S`); quota = deploy config `callers.<name>.embed.max_pending`.

**Admission** (`embedgate.admission`, a pure function; decided after getting the slot):

| Situation | Interactive query (`query`) | Bulk indexing (`batch`) |
|---|---|---|
| The generation engine is generating (in-flight generation requests in the proxy) | admit (a query takes tens of ms) | **yield**: 429 + `Retry-After` |
| The host heavy-work lock is held by a job **to yield to** (deploy config `heavy_lock_*`; `embedgate.heavy_busy` tries a non-blocking shared lock + reads the holder card → `holder_yields`) | admit | **yield** |
| The host heavy-work lock is held by a job that "only takes the lock to queue among its peers" (card why matches `heavy_lock_no_yield_why_prefixes`) | admit | **admit** |
| Worker not running, and total memory minus the resident generation model (that profile's `peak_gb`) cannot fit the embedding model | 503 (configuration problem: this host can never fit it) | same |
| Worker not running, current available memory − model requirement < `config.EMBED_FLOOR_MB` | 503 + `Retry-After` | 429 yield |
| Worker running, current available memory < `config.EMBED_FLOOR_MB` | admit (the model is already in memory) | **yield** |
| Cannot tell (probe unreadable) | admit | **yield** (unknown counts as busy; batch is not urgent) |

- Model requirement = `config.embed_need_mb` (`EmbedModel.peak_gb` × `config.EMBED_MEM_HEADROOM`); if the resident profile's peak was not measured at the current window → the "minus the resident model" row cannot be decided (`embedgate.usable_mb`).
- "Currently available" = `_internal/memprobe.available_mb`: the smaller of two measures -- macOS's memory-pressure measure (`kern.memorystatus_level`) does not count Metal's dirty memory as used
  (with a 32GB resident engine on friday it reported 93% free), so it is min'd with `vm_stat`'s "uncommitted" measure. Calibrated 2026-12-06: `EmbedModel.peak_gb` (4.2GB) is already the full
  32×1024 batch `phys_footprint_peak`; with `EMBED_MEM_HEADROOM = 1.05` (4516MB) + `EMBED_FLOOR_MB = 3584` (3.5GB) = an 8100MB cold-start threshold,
  which on a 64GB host with oMLX resident (~39–43GB wired) blocks genuinely tight memory below 8.1GB without falsely rejecting the normal 8.4–10.9GB available range.
- Interactive query + worker running = memory is not checked (saves one sysctl per query).
- The usage log records per caller: `model` = `embed:<model>:<query or batch>`, `priority` = query / batch, `queue` / `queue_wait_ms` = queue outcome and duration, and a yielded request's `error` holds the reason.

## 5. Measurements (2026-10-21 friday; test proxy = a separate instance of the new code on its own port, production proxy untouched)

| Item | Measured |
|---|---|
| Cold start (first query: spawn worker + import torch + load + encode) | 3.9 s |
| Warm query (through the proxy, including the healthz probe) | 58–88 ms |
| Batch of 32 chunks × 1024 tokens (while an A/B was using the GPU) | 6.3 s |
| Worker `phys_footprint_peak` | 4,215 MB (`EmbedModel.peak_gb` is registered from it; ⛔ do not use RSS as the peak, MPS memory is not fully counted in RSS: the same worker had RSS 2.7GB, footprint 4.2GB) |
| Heavy-work lock held | batch 429 "…heavy-work lock held…yield"; queries still 200 |
| Generation engine generating (one real generation through the proxy) | batch 429 "…generating (1 in flight)…yield"; queries still 200; batch resumed after generation finished |
| Idle 60 s (test profile) | the worker exited on its own ("idle 64s → exit"), the next request cold-started again |

End to end (the dev harness's session retrieval, same day): 5,001 real text chunks encoded through the proxy / worker; the first tick encoded 4,000 by quota, the second finished the rest; 3s / 32 chunks when idle.
⚠ It later turned out that batch embedding was told to yield most of the time on the host (on 2026-10-22, 21 of 23 ticks yielded and encoded nothing; the heavy-work lock was almost always held by the harness's own back-to-back
full test runs; fixed 2026-10-24). The harness's fix had two halves: ① on a 429 the caller waits out `Retry-After` within its tick and resends the same batch (the caller's job; this repo's client still does not wait);
② read the lock-holder card and only yield to **dev pods'** heavy work, not to the harness's full test runs. ② is a server-side rule and was merged into this repo: `embedgate.heavy_busy` → `holder_yields`,
with the card path and the "don't yield" prefixes in the deploy config (`heavy_lock_holder_card` / `heavy_lock_no_yield_why_prefixes`; friday's config has the harness's two prefixes).

## 6. Installation (one-time on the host; done on friday 2026-10-21)

```bash
~/.pyenv/versions/3.13.14/bin/python3 -m venv ~/venvs/embed
~/venvs/embed/bin/pip install torch sentence-transformers          # 2026-10-21: torch 2.14.1 / sentence-transformers 6.2.0
~/venvs/qwen/bin/hf download Qwen/Qwen3-Embedding-0.6B --revision <the revision pinned in models/qwen3_embedding_0_6b.py> --local-dir ~/models/Qwen3-Embedding-0.6B
```

- venv path = deploy config `embed_venv`; weights directory = `~/<EmbedModel.rel>`; only the revision pinned in the model profile is accepted. ⛔ Do not install into the engine's venv.
- Verify: `body.embed` is present in `bin/local-llm health --json --config deploy/friday/serve.json`; then send one `query` from a caller (a few seconds for the cold start).

## 7. Known limits

- Only the first `config.EMBED_MAX_TOKENS` tokens of each input are encoded (why not more: at 2048 recall did not improve at all and encoding was 1.5× slower; see the model doc).
- Cosine distance does not separate "relevant / irrelevant" (best relevant chunk distance p50 0.35, top-10 irrelevant chunks p50 0.40): callers should not use a distance threshold as a criterion; rank by position.
- Changing the model / dimensions = callers must recompute all their vectors.
