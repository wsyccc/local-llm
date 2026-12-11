# Qwen3.8-27B-8bit (mlx-community) -- measured facts, decision history, how to measure

> **Retired 2026-11-29**: the resident model on friday was replaced by Inkling-2-Mini
> ([inkling-2-mini-sq20.md](inkling-2-mini-sq20.md)); the model files and the mlx-vlm venv were deleted.
> The profile stays in the registry (numbers are still measured; to roll back, re-download and point the deploy config
> back at it).

> **Profile (single source of truth) = `src/local_llm/models/qwen3_8_27b_8bit.py`**: thinking fields and valid levels,
> draft model (pinned revision), APC parameters, prefill chunk length, deploy window, measured peak per engine profile
> and the window it was measured at, caveats for callers. This page only records **how things were measured and when
> they were decided**; rules and numbers live in the profile (re-measure before changing any number there, §6).
> Raw data and reproduction scripts: NAS archive `artifacts/work/qwen-agent-eval/` (`RESULTS*.md`, `data/`,
> `data/e3e4/REPORT-tables.md`). Host: friday, Mac mini M5 Pro (18-core CPU / 20-core GPU) 64GB. Engines: mlx-vlm 0.7.9
> (mlx 0.32.4) / mlx-dspark.
> Related: server [../design/serve.md](../design/serve.md) · agent measurements [../design/agent.md](../design/agent.md).

## 1. What this model is

- `mlx-community/Qwen3.8-27B-8bit`, **with vision** (`Qwen3_5ForConditionalGeneration`; mlx-community has no text-only
  27B build). Main model revision at the E0 inventory: `815b83c0…` (note: the profile pins only the draft model's
  revision, not the main model's). Native context `ChatModel.native_context`; deploy window `CONTEXT_WINDOW`.
- **Hybrid attention** (48 of 64 layers are linear attention): linear-layer state can only be restored from a
  **checkpoint** => the prefix cache can only store whole snapshots (§3.3); this is the root of all its caching
  behavior.
- Speculative-decoding draft = `incoai/Qwen3.8-27B-DFlash2` (`DRAFTER`, pinned revision); tool parser `qwen3_coder`;
  KV not quantized.

## 2. Decision history (dated)

| Date | Decision | Basis |
|---|---|---|
| 2026-10-21 | Use the vision variant (the work side needs vision too); never keep two 27B copies resident | - |
| 2026-10-21 | Option B chosen = resident `vlm-dflash2` (mlx-vlm + DFlash 2): one server for both vision and speculative decoding, at the cost of ~11% slower long compression outputs than `dspark-dflash2` | §3.1 |
| 2026-10-21 | Keep DFlash 2: ~1.8-2.0x faster on both engines, no swap on either, only 2-4 GB more | §3.1 |
| 2026-10-22 | APC snapshots 8 / 12GB become the new default (`APC`) | §3.3 |
| 2026-10-22 | Prefill chunk 512 becomes the new default (`PREFILL_STEP_SIZE`) | §3.4 |
| 2026-10-22 | Speculative decoding stays DFlash 2 (MTP is slower); mlx-vlm not upgraded from 0.7.9 to 0.7.10 (protocol gaps not fixed) | §3.5 / §3.7 |
| 2026-10-22 | Window 32K -> 64K (`CONTEXT_WINDOW`; agent clients compact early inside 32K, and a turn reading whole files in parallel hits 400); the extra memory is accepted, not clawed back with KV quantization; no switch to MoE. Rationale: friday's primary job is serving local AI; other workloads on it are nice-to-have | §3.6 / §4 |
| 2026-10-25 | Thinking switch / levels / seed measured against `10.0.0.9:18080` (recorded in `THINKING` and caveats) | §3.2 |

## 3. Measurements

### 3.1 Engine profile A/B (2026-10-21, `serve bench`; 32K window, engine-default APC)

Inputs are real work: summarizing a work-session transcript (23.9K characters => 11,489 tokens); compressing a pm2 log
(24KB => 10,606 tokens). Temperature 0, cap 800 tokens; each profile starts the engine once (cold load) -> warm-up ->
two real tasks -> vision probe. Peak = engine process `phys_footprint_peak` (including load); swap = `vm_stat`
Swapouts delta.

| Profile | Vision | Summary: decode tok/s · first token | Compression: decode tok/s · first token | Acceptance length | Engine peak | swap |
|---|---|---|---|---|---|---|
| `dspark-baseline` (mlx-dspark, no speculation) | no, answers `NO_IMAGE` | 9.65 · 25.9s | 9.81 · 26.1s | 1.0 | 37.4 GB | 0 |
| `dspark-dflash2` (mlx-dspark + DFlash 2) | no, answers `NO_IMAGE` (2/2) | **17.1** · 30.7s | **20.0** · 29.3s | 2.67 / 2.90 | 39.6 GB | 0 |
| `vlm` (mlx-vlm, no speculation) | yes, 10 of 11 fixed images exact, 1 partial | 9.40 · 24.7s | 9.73 · 27.6s | - | 36.5 GB | 0 |
| `vlm-dflash2` (mlx-vlm + DFlash 2) | yes, the same 11 images identical to `vlm`; separately through the proxy 10 of 12 exact, 2 partial | **16.7** · 26.8s | **17.7** · 26.5s | not reported | 40.8 GB | 0 |

- The slow first token is prefill: ~11K-token inputs run at ~400-490 tok/s on both engines (25-30s); from the second
  turn of a conversation the prefix cache helps.
- Cold load (weights not in the page cache): 42s for mlx-dspark the first time; 4-10s with a warm page cache.
- DFlash 2 speeds up **real long inputs** by 1.78x / 2.04x (mlx-dspark) and 1.78x / 1.82x (mlx-vlm), below the 2.87x
  of `mlx-dspark benchmark` on short prompts.
- **mlx-dspark cannot do vision** (measured + read the source): `mlx_dspark/tools.py::_flatten_content` drops non-text
  message parts; `load.py::_route_target` routes qwen3_5 to mlx-lm's text-only loader (the vision tower is sanitized
  away); the measured prompt was only 39 tokens and the answer `NO_IMAGE`. => Both dspark profiles have `vision=False`.
- All vision mistakes are the same kind: **runs of repeated digits read one digit short** (`327388` -> `32788`,
  `537660` -> `53760`), with or without DFlash 2 => the model's own reading (-> caveats).
- Both profiles **miscounted** startups in the log (61 actual, answered 48 / 50) => counting / extracting numbers goes
  to code, the model only phrases (-> caveats). The two profiles' answers are not byte-identical (divergence on
  floating-point ties).

### 3.2 Thinking switch and levels (E0 2026-10-22 three-layer check + measurement on 2026-10-25)

- E0 method: dump the request body as-is -> read the code to confirm the proxy only pins `model` -> compare engine
  prompt tokens per level against an offline render of the same chat_template + `thinking_enabled` in `/metrics`.
- The engine reads only **top-level** `enable_thinking` / `reasoning_effort` (mlx-vlm 0.7.9
  `server/request_normalization._build_gen_args`); `chat_template_kwargs` is **ignored** (no thinking even with it,
  prompt tokens identical).
- Neither given = no thinking (the server default, not the official xhigh); only the effort field = thinking on
  (measured 2026-10-25: sending only `reasoning_effort: medium` produces reasoning output); `enable_thinking: false` =
  no thinking. The template accepts only low / medium / xhigh; **high / minimal -> HTTP 500**.
- Levels are not hard budgets: tokens generated on three small questions (off / low / medium / xhigh): p1 4 / 384 / 181
  / 202, p2 3 / 398 / 177 / 290, p3 4 / 277 / 247 / 180 -- low longer than xhigh; off got all three wrong (1.3-2.0s),
  any level got all right (7.4-18.8s). Choosing a level per task type: [../design/agent.md](../design/agent.md) §3.2.
  `reasoning_tokens` in `/metrics` is always 0 and unusable.
- **Repeating the same request gives byte-identical output**: speculative profiles sample with position-seeded random
  numbers, constant when the request has no `seed` => retries must change the seed (re-verified 2026-10-25;
  -> caveats).

### 3.3 Prefix cache (APC) snapshots (E2 mechanism + E3 2026-10-22 per-setting measurements)

- Mechanism: hybrid attention => APC **stores only whole snapshots** (KV of the 16 full-attention layers + linear-layer
  state, ~1GB per snapshot for a 15K-token session); the block pool is never used (`pool_used` in `/v1/cache/stats` is
  always 0; `APC_NUM_BLOCKS` is not a lever) => hits are decided by "how many snapshots are kept" x "how much memory
  they may use". Engine default is 2 snapshots + an automatic cap (working set / 10, ~5GB on friday): every request
  > 2048 tokens stores two snapshots ("end + nearest 2048-aligned point") => as soon as two callers alternate requests
  > 2048 tokens, each evicts both of the other's snapshots and both sides recompute everything every turn.
  Note: `evictions` in `/v1/cache/stats` does not count replaced checkpoints; look at `exact_hits` / `exact_stores`.
- E3 measurements (median seconds of full recompute per turn for turns 3-6 of a work session, hit rate in parentheses;
  G = the interactive request's own median first token):

| Snapshots / memory cap | Alternating with 3.9K requests | Alternating with 13K requests | Two long sessions alternating | Codex source alternating with 3.9K | APC resident peak | Engine peak |
|---|---|---|---|---|---|---|
| 2 / auto (old default) | 38.5s (0%) · G 9.5s | 39.2s (0%) · G 31.7s | 41.8s (0%) | 36.4s (0%) | 2.2GB | 41.2GB |
| 4 / auto | 1.5s (96%) · G 9.2s | 36.1s (0%) · G 31.4s | 36.0s (0%) | 2.1s (94%) | 4.3GB | 42.6GB |
| 6 / 8GB | 1.6s (96%) · G 5.5s | 44.4s (0%) · G 36.9s | 37.0s (0%) | 2.2s (94%) | 5.0GB | 43.8GB |
| **8 / 12GB (current)** | **1.6s (96%) · G 5.0s** | **1.5s (96%) · G 2.2s** | **1.8s (95%)** | **2.2s (94%)** | 8.2GB | **46.0GB** |
| 8 / 12GB + block pool 2048 -> 512 | 1.5s (96%) | 1.6s (96%) · G 2.7s | 1.8s (95%) | 2.5s (94%) | 8.2GB | 46.0GB |

- Consecutive sessions / alternating with short requests already hit; speed, quality and vision are unaffected (within
  the noise floor). The cost is memory (APC resident up to ~8GB).
  Switching thinking level also invalidates the cache: off -> low / xhigh recomputes everything (34s for 13.8K),
  off -> medium only falls back to the nearest 2048-aligned point.
- These settings can only be passed via env (mlx-vlm has no CLI flags for them): `engines/mlx_vlm.py` writes
  `APC_ENABLED=1` / `APC_DISK_ENABLED=0` (never to disk) / snapshot count / memory cap; the health check
  `<engine>[settings]` compares against `engines.settings_want`. Rollback = back to 2 / engine default -> restart the
  engine.

### 3.4 Prefill chunk length (E3 2026-10-22, `serve fairness-probe` 120s)

When an interactive request preempts a background one, the preempted request stops only after finishing **its current
chunk** of prefill => the chunk length is directly the extra wait for the interactive request.

| Chunk | Foreground p95 | Background finished / preempted / rejected | Long-input prefill tok/s (summary / compression) |
|---|---|---|---|
| 2048 (mlx-vlm default) | 4.87s | 1 / 15 / 3 | 411 / 405 |
| 1024 | 2.81s | 1 / 13 / 1 | 354 / 358 |
| **512 (current)** | **1.71s** | 1 / 14 / 1 | 372 / 381 |

Long-input prefill speed at all three settings is within the noise floor of reruns of the same config (354-415 tok/s);
no measurable slowdown. CLI `--prefill-step-size`, compared by the health check `<engine>[argv]`.

### 3.5 Speculative decoding: DFlash 2 vs MTP vs off (E3)

| Profile | Summary / compression / code decode tok/s | Tool-call tasks (~50 tokens) / function tasks median decode | Quality · vision | Memory after load |
|---|---|---|---|---|
| off | 8.7 / 8.8 / 9.2 | 9.1 / 9.2 | 9/10 · 10/10 · 12/12 · 7/7 | 28GB |
| MTP (`mlx-community/Qwen3.8-27B-MTP-8bit`) | 16.3 / 18.6 / 23.2 | 21.3 / 22.4 | same | 28GB |
| **DFlash 2 (current)** | 16.2 / 20.6 / 30.6 | 28.8 / 28.4 | same | 32GB |

MTP is 1.9-2.5x faster than **no speculation**; versus DFlash 2: equal on long text, -24% on code, -26% on short outputs
=> keep DFlash 2. MTP's only advantage is a smaller draft (456MB vs 3.6GB).
Speculative decoding is just as effective on agents' short outputs.

### 3.6 Window and KV quantization (E3; decided 2026-10-22: 64K, no KV quantization)

| Profile | Decode (summary / compression / code) · summary prefill | Quality · vision | Cache (13K alternation / two long sessions) | APC resident / engine peak |
|---|---|---|---|---|
| 8 / 12GB (32K) | 15.5-16.3 / 17.1-19.6 / 27.6-31.0 · 371-381 | 9/10 · 10/10 · 12/12 · 7/7 | 1.5s / 1.8s | 8.2 / 46.0GB |
| + KV 8bit | 13.3 / 18.6 / 28.8 · 338 | 8/10 · 10/10 · 12/12 · 7/7 | 1.8s / 2.0s | 5.1 / 41.2GB |
| + KV 4bit (turboquant did not apply, effectively uniform) | 13.7 / 16.2 / 28.6 · 334 | 9/10 · 10/10 · 12/12 · 7/7 | 1.7s (the 13K one itself misses) / - | 3.4 / 40.3GB |
| window 65536 | 14.5 / 19.5 / 26.7 · 391 | - | - | engine peak 49.5GB |

- 64K: 42,712-token input prefill 139.2s (307 tok/s), decode 13.0 tok/s, engine peak 49.48GB (APC resident 0GB and
  prefill chunk 2048 in that run).
- KV 8bit brings the peak back to 41GB at the cost of ~10% slower cold long-context prefill and slightly slower decode;
  the small task set shows no quality difference, but it is too small to prove equivalence -- not enabled.
- Note: with KV quantization on, mlx-vlm ignores `MAX_KV_SIZE` (per its log), yet the context budget check still
  rejects by `max_kv_size`.

### 3.7 mlx-vlm 0.7.9 -> 0.7.10 (E3) -- not upgraded

Streaming tool parsing crashes on union-typed parameters (`unhashable type: 'list'`, no `[DONE]`) and `/v1/responses`
drops `type:"custom"` tools -- identical in both versions; "after a client is killed the next request is cancelled with
0 tokens" did not reproduce in 16-24 attempts on either version. Speed, quality and vision are the same => not
upgraded; the gaps are worked around in the client ([../design/agent.md](../design/agent.md) §6).

## 4. Other model variants / quantizations (E4 2026-10-22; all with APC 8 / 12GB + chunk 512)

| Profile | After load / peak | Summary / compression / code decode · summary prefill | Functions · tools · digit images (exact/partial/unreadable) · screenshot Q&A | Pi T4 / T5 / T2 / T3-medium (s) |
|---|---|---|---|---|
| **27B 8bit + DFlash 2 (current)** | 32 / 46.0GB | 16.9 / 19.3 / 29.8 · 356 | 9/10 · 10/10 · 12/0/0 · 7/7 | 8 / 46 / 34 / 164 |
| 27B 6bit (lmstudio-community) + DFlash 2 | 25 / 45.1GB | 8.0 / 8.0 / 9.8 · 340 | 10/10 · 10/10 · 12/0/0 · 7/7 | 12 / 68 / fail (loops) / 267 |
| 27B 6bit, no speculation | 22 / 31.8GB | 12.4 / 12.4 / 13.0 · 428 | 10/10 · 10/10 · - · - | - / - / ok 42 / - |
| 27B 4bit (affine) + DFlash 2 | 19 / 37.9GB | 21.8 / 24.9 / 34.9 · 387 | 9/10 · 10/10 · 12/0/0 · 7/7 | 8 / 50 / 35 / 476 |
| 27B mxfp4 + DFlash 2 | 18 / 38.1GB | 11.8 / 12.7 / 16.1 · 366 | 7/10 · 10/10 · 12/0/0 · 7/7 | 9 / fail / fail / 137 |
| 35B-A3B MoE 8bit (no speculation) | 36 / 43.1GB | 63.3 / 64.1 / 68.3 · 1585 | **10/10** · 10/10 · **0/6/6** · 7/7 | **4 / 14 / 25** / 418 |
| 35B-A3B MoE 4bit | 20 / 27.2GB | 93.3 / 94.8 / 104.7 · 1808 | 8/10 · 10/10 · 0/7/5 · 6/7 | 4 / 17 / - / 193 |

- Lower-bit 27B is not worth it: 4bit is 14-35% faster per token and saves ~8GB, but code-writing agent tasks take
  twice the turns and 4x the tokens, T3 162 -> 476s; 6bit with the draft is actually slower; mxfp4 loses quality.
  The community's "low-bit is 1.3-1.8x faster" holds only for single-token decode; for agents what matters is how many
  tokens it takes to finish a task.
- MoE 35B-A3B is the real "fast tier" (decode / prefill ~4x), but only one model can be resident: it misreads small
  digit images (ordinary screenshots 7/7 are fine) and burns tokens on code-writing agent tasks => not switched
  (2026-10-22). Switching = add a model profile (model dir + draft) + point the deploy config at it.

## 5. Where the current profile's peaks come from

| Profile | Source of `peak_gb` / `peak_ctx` |
|---|---|
| `dspark-dflash2` / `dspark-baseline` | §3.1 (2026-10-21, 32K, engine-default APC) |
| `vlm` | measured under the E3 new defaults (APC 8 / 12GB + chunk 512), 32K |
| `vlm-dflash2` (resident) | the 64K run in §3.6 (the peak reached by the 42,712-token long input) |

`models.peak_problem`: `peak_ctx` != current window = the peak cannot be used for memory budgeting (health check
`serve[deploy]` DRIFT; embedding's "after deducting the resident model" cannot be decided).

## 6. How to measure (follow this before changing numbers in the profile)

- **A profile's speed / vision / peak** ([../design/operations.md](../design/operations.md) §5):

  ```bash
  pm2 stop local-llm-engine
  bin/local-llm serve bench --config deploy/friday/serve.json --profile vlm-dflash2 \
      --case summary=/path/to/session.txt --case compress=/path/to/pm2.log --vision-digits 327388,537660,104729 --out /tmp/bench.json
  pm2 start local-llm-engine
  ```

  The peak is `footprint_end.phys_footprint_peak` in the result, and `peak_ctx` is the window at measurement time; to
  compare two profiles use the same inputs and the same digit images.
- **Noise floor** (measure it before drawing conclusions): 9 reruns of the same decode config gave summary decode
  14.5-16.6, compression 17.1-23.1, code 26.7-31.0 tok/s, prefill 354-415 tok/s; small quality tasks flip on two
  borderline items (8-9/10 for every profile) => differences within these ranges do not count.
- **Always take each profile's effective settings from the engine's `GET /v1/settings`** (never trust what the
  launcher thinks it passed: in one experiment a default was changed midway and every later profile silently carried
  it).
- **Interactive latency / chunk length**: `bin/local-llm serve fairness-probe --config deploy/friday/serve.json --seconds 120`
  (pick a time when nobody is using it).
- **Thinking fields**: before changing the profile's `THINKING`, redo the three-layer check in §3.2 (or at least: only
  the effort field -> any reasoning? neither given -> any? high -> 500?).
- **Cache alternation**: replay a real session for 6 turns x several alternation patterns (consecutive, with short
  requests, with 3.9K / 13K requests, two long sessions) and read hit tokens and prefill seconds from the engine log.
- **Still to measure**: `vlm-dflash2` with "snapshots full + one 64K request" at the same moment has not been measured
  separately (the 64K run had 0GB APC resident and chunk 2048) -- to measure it, fill the snapshots under the current
  settings (cache alternation replay), then send one long request close to the window, read
  `phys_footprint_peak`, and update `vlm-dflash2.peak_gb`.
