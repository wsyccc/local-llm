# Qwen4-35B-A3B-oQ8e-mtp (oMLX 0.8.5, M5 NAX Metal) -- measured facts, decision history, how to measure

> **Profile (single source of truth) = `src/local_llm/models/qwen4_35b_a3b_oq8e.py`**: caller-side thinking fields
> (`THINKING`), engine-side wire format (`WIRE`), locked oMLX settings (`BUILD`), deploy window (64K), measured peak
> (43.0GB), caveats. This page only records **how things were measured and when they were decided**; rules and numbers
> live in the profile (re-measure before changing any number there, §6). Engine adapter: `src/local_llm/engines/omlx.py`.
> Host: friday, Mac mini M5 Pro (18-core CPU / 20-core GPU) 64GB, macOS 27.2.1; model, settings and SSD KV cache all on
> the Thunderbolt 5 external drive `/Volumes/Models/omlx/`.
> Baselines: the previous resident model, Inkling-2-Mini SQ-20 [inkling-2-mini-sq20.md](inkling-2-mini-sq20.md)
> (retired 2026-12-05); the earlier 27B 8bit [qwen3.8-27b-8bit.md](qwen3.8-27b-8bit.md).
> Raw per-item data and scripts are archived on the NAS: `artifacts/work/qwen4-omlx-switch-20261205/`.

## 1. What the model is, where it is installed

- `mlx-community/Qwen4-35B-A3B-oQ8e-mtp` (oQ8e mixed-precision 8-bit quantization): MoE with 35B total / 3B active
  parameters per token + a 20.48B PLE N-gram table (23.04GB / 21.46 GiB) + vision tower (0.89GB / 0.83 GiB) + built-in
  Lightning MTP head (0.91GB / 0.85 GiB); 62.05GB / 57.79 GiB in total.
- Engine: `oMLX 0.8.5` (GitHub release `omlx-0.8.5-cp313-cp313-macosx_15_0_universal2.whl`, ships precompiled M5 NAX
  Metal kernels, no full Xcode needed) + `xgrammar 0.2.9` (strict `response_format: json_schema`), installed in a
  dedicated Python 3.13 venv `~/venvs/omlx`.
- External drive layout (deploy config `omlx` block, `deploy/friday/serve.json`):
  - `model_dir`: `/Volumes/Models/omlx/models` (the subdirectory `Qwen4-35B-A3B-oQ8e-mtp` is the model id oMLX uses)
  - `base_path`: `/Volumes/Models/omlx/base` (`serve engine` atomically writes `model_settings.json` before starting and
    sets `HF_HOME=<base_path>/hf-cache`)
  - `cache_dir`: `/Volumes/Models/omlx/cache` (`--paged-ssd-cache-dir`, SSD KV cache and vision feature cache)
  - `cache_max_size`: `"512GB"` (`--paged-ssd-cache-max-size 512GB`, an explicit generous cap on a dedicated 1.8 TiB
    external drive instead of an unbounded `auto`)
- **PLE SSD offload**: with `qwen4_ple_ssd_offload: true` the 21.46 GiB N-gram table stays on SSD and is read row by
  row, bringing resident weights down to 36.33 GiB (oMLX log `actual: 36.68GB / local estimate: 38.15GB`).
  `--memory-guard safe` (dynamic cap 34.6GB) refuses to load with 507, so `--memory-guard balanced` (dynamic cap
  ~46.9GB) is required.
- **Why not mlx-vlm / Strata `UD-Q8_K_XL`**:
  - `mlx-vlm 0.8.3`'s `ple_storage.py` needs an offline re-export of the directory and `_QUANTIZATION_LAYOUTS` lists only
    `group_size=32`; it lacks M5 NAX kernels and native built-in MTP.
  - `Strata 0.2.28 + UD-Q8_K_XL` (64K) has strong quality (vision 23/23), but needs about 69 GiB in total
    (`qwen4_fit` marks it `drive`): cold load immediately causes **10-12 GiB of swapouts**, free pages drop to
    ~0.2 GiB, and it is 35-45% slower than oMLX; not suitable as resident on a 64 GiB machine. The Strata software and
    its auto-update cron stay on the host (standby mode).

## 2. Protocol (2026-12-05: read the oMLX 0.8.5 source + measured directly against `:18091`)

### 2.1 Thinking fields

With `enable_thinking: false` in `model_settings.json`, the same question ("what is 17*23? answer with the number
only"), temperature 0, directly against oMLX:

| Request | Tokens generated / thinking characters | Notes |
|---|---|---|
| `enable_thinking: false` / nothing given / `chat_template_kwargs.enable_thinking: false` | 3 / 0 | off |
| only `reasoning_effort: none / minimal / low / medium / high / xhigh` | 3 / 0 | **still off** (locked by `model_settings.enable_thinking=false`) |
| `enable_thinking: true` + `reasoning_effort: medium` | 15 / 13 | on (`omlx/reasoning_effort.py` maps `medium` to `high`) |
| `enable_thinking: false` + `reasoning_effort: medium` | 3 / 0 | off (the top-level switch wins) |

- => The caller contract is unchanged (`THINKING`: top-level switch + effort, effort alone = on, neither = off); the
  proxy, per `WIRE` (`switch_field="enable_thinking"`), always writes `enable_thinking: true/false` explicitly,
  translates `medium` to `high`, and when thinking is off removes `reasoning_effort` and the thinking keys in
  `chat_template_kwargs`.
  Pitfall card `docs/pitfalls/models/omlx-thinking-requires-explicit-enable-thinking.md`.

### 2.2 Other

- `/health`: returns 503 `{"status": "loading"}` while preloading the resident model, then 200 `{"status": "healthy"}`
  (`engines/omlx.py::is_ready`).
- `response_format` `json_schema`: strict grammar constraints work when `xgrammar` is installed (JSON 6/6, no
  degradation warning).
- Auth: the engine key goes via env `OMLX_API_KEY` (not on the `ps` command line); `--headless` plus `OMLX_HEADLESS=1`
  disable the Web UI.

## 3. Speed and memory (2026-12-05, exclusive maintenance window; same 95-task script and materials as the 2026-11-29 Inkling run, 64K window)

### 3.1 Speed

| Case | Inkling SQ-20 (previous) | oMLX 0.8.5 `oQ8e-mtp` (baseline `a8=on`) | **oMLX experiment A (`a8=off, mtp=on`, production setting)** | Strata 0.2.28 `UD-Q8_K_XL` |
|---|---|---|---|---|
| Cold load to ready | ~8s | 22s | 11-22s | 58-83s |
| Short prompt: first token · decode tok/s · end-to-end | 0.38-0.42s · 37.0-37.2 · 11s | 0.31-0.42s · 42.7-62.6 · 6.4-8.7s | **0.25s · 59.1 · 6.3s** | 0.67-0.80s · 29.5-30.8 · 11.3s |
| 4K (4.6K vs Inkling 5.8K tok) | 5.3-5.5s · pre 1054-1097 · dec 35.2 · 16.7s | **2.0-5.4s · pre 862-2308 · dec 58.3-64.6 · 7.8-11.8s** | - | 3.3-3.5s · pre 1316-1397 · dec 43.8-47.9 · 12.1s |
| 30K (37.8K vs Inkling 44.4K tok) | 50.0-51.4s · pre 864-890 · dec 29.3 · 64.3s | **15.7-19.6s · pre 1931-2402 · dec 51.7-59.3 · 21.4-25.9s** | - | 27.6-27.7s · pre 1367-1370 · dec 45.1-46.4 · 35.3s |
| 42K (42.7K vs Inkling 50.2K tok) | 60.8-60.9s · pre 824-826 · dec 28.6 · 74.8s | 18.0-20.4s · pre 2093-2375 · dec 63.6-64.7 · 23.8-26.0s | **19.5s · pre 2192 · dec 65.7 · 24.8s** | 31.1-33.4s · pre 1280-1376 · dec 45.8-48.6 · 39.5s |
| Multi-turn cache hit (14.6K vs 18.8K tok) | 0.394s (hit 18,877) | **0.340s (hit 14,591)** | - | 0.277s (hit 14,635) |
| Full 95 tasks + probes, total time | ~15-20 min | **7m17s** | - | 11m05s |

- Turning `a8_prefill_enabled=False` costs almost nothing on 42K prefill (19.5s / 2,192 tok/s); keeping
  `mtp_enabled=True` holds 42K decode at 65.7 tok/s (experiment B with MTP off dropped to 54.0 tok/s, 18% slower).

### 3.2 Memory (64K window; sampled every 2s, `vm_stat` + `footprint`)

| Item | Inkling SQ-20 | oMLX `oQ8e-mtp` (full suite / experiment A) | Strata `UD-Q8_K_XL` |
|---|---|---|---|
| `phys_footprint` idle / peak | 4.9GB (excludes mmap) | 38.0GB / **43.0GB** (experiment A 42.0GB) | 40.1GB / 47.0GB |
| System `wired` peak (baseline ~2.3GB) | 27.5GB (real usage 25.0GB) | **44.34GB** (experiment A 43.88GB) | 41.62GB (RAM+wired maxed out at 64G) |
| Swapouts delta / lowest memory level | 0 / 55 | **0** (experiment A +184 pages = 2.9MB) / 23-27 | **+10.25-12.32 GiB** (swap on cold load) / 28 |

## 4. Quality and targeted investigation (the same 80 tasks + the 550087 post replay)

| Group | Inkling SQ-20 | oMLX `oQ8e-mtp` (`a8=on` -> **`a8=off` production**) | Strata `UD-Q8_K_XL` | Notes |
|---|---|---|---|---|
| 10 function-writing tasks | **10/10** (103s) | 9/10 (46s, `get_path` wrong) | 9/10 (75s, `roman_to_int` wrong) | |
| 10 tool-call tasks | 10/10 (33s) | **10/10** (9s) | 10/10 (15s) | |
| 18 tool-judgment tasks | **17/18** (109s) | 16/18 (46s, `error-count` / `since-filter` wrong) | 16/18 (77s, same 2) | 0 hard violations everywhere |
| Vision: 16 digit images + 7 screenshot Q&A | 20/23 (14/16 + 6/7) | 19/23 (13/16 + 6/7, identical across 3 controlled settings) | **23/23** (16/16 + 7/7) | real screenshots 6/7, on par with Inkling; recorded in `caveats` |
| 8 Chinese-language tasks (2 with thinking on) | 7/8 (58s, date arithmetic wrong) | **8/8** (13s) | **8/8** (27s) | Qwen4 fixes the date-arithmetic task |
| 6 JSON tasks (`json_schema` 3 + prompt 3) | 6/6 (14s) | **6/6** (6s, no `xgrammar` warning) | 6/6 (8s) | |
| 5 Gideon-typical calls | 5/5 (15s) | **5/5** (7s) | 5/5 (11s) | |
| 550087 post, thinking off | - | **PASS** (338 tok, 76.7 tok/s, 5.4s) | PASS (282 tok, 49.9 tok/s) | |
| 550087 post, thinking on (`temp=0, high`) | original failure: early `length` at 2528 tok | `a8=on` FAIL (repetition hits 12K) -> **`a8=off` PASS** (3,689 tok, 61.9 tok/s, 59.8s, valid JSON) | PASS (2,675 tok, 42.0 tok/s) | **`a8_prefill=False` fixes it at the root** |

- **Controlled-experiment conclusions (2026-12-05)**:
  - `550087` repetitive high-effort thinking loop: with `a8_prefill_enabled=False`, `temp=0` `medium`/`high` and
    `temp=0.6, top_p=0.95` `medium`/`high` **all 4/4 converged cleanly within 60s to valid JSON** (`finish=stop`); no
    temperature or penalty changes needed.
  - Vision 19/23 (`330820->3308820`, `570022->5700022`, `900088->9000088`, `code-output->10`): with the cache cleared
    under the three settings `a8/mtp = T/T, F/T, F/F`, the wrong items and their outputs were byte-identical, ruling
    out the acceleration switches; attributed to the `oQ8e` / `mlx-vlm` vision path itself and recorded in the
    profile's `caveats`.
- **Token estimator calibration**: `context.estimate_tokens` text ratios 1.105-1.588 (all >= 1; Qwen4 uses 17-29% fewer
  tokens than Inkling); image estimates exactly equal the client's Qwen formula (366 / 450 / 382 / 478 / 882) => no
  client change needed.

## 5. Decision history

| Date | Decision | Basis |
|---|---|---|
| 2026-12-05 | Exclusive maintenance-window comparison of oMLX 0.8.5 `oQ8e-mtp` vs Strata `UD-Q8_K_XL` vs Inkling SQ-20; then an 8-minute controlled probe that pinned down `a8_prefill=False` | §3 / §4 |
| 2026-12-05 | Production switched to **oMLX 0.8.5 + `Qwen4-35B-A3B-oQ8e-mtp`** (experiment A settings, model and cache all under `/Volumes/Models/omlx`); Inkling and the Strata Qwen4 model files deleted; **the Strata software and auto-update cron kept** (standby mode, keeps tracking Control in the background) | faster across the board (42K prefill 3x, decode 2.2x), 0 swap, the 550087 high-effort loop fixed at the root, Chinese tasks 8/8 |

## 6. How to measure (follow this before changing numbers in the profile)

- The same 95-task + 550087 script is on the NAS at `artifacts/work/qwen4-omlx-switch-20261205/harness/compare_qwen4.py`.
- Before upgrading oMLX or changing the model quantization, rerun in a maintenance window: (1) `proto` (thinking-switch
  matrix), (2) `550087` `temp=0 high` (confirm no repetition loop), (3) `42k` cold prefill/decode + `memsample.py`
  (check `phys_footprint` / `wired` / `Swapouts=0`), (4) `vision` + `json` + `gideon`.
