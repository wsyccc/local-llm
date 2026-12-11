# Inkling-2-Mini SQ-20 (Strata, Metal) -- measured facts, decision history, how to measure

> **Profile (single source of truth) = `src/local_llm/models/inkling_2_mini_sq20.py`**: caller-side thinking fields
> (`THINKING`), engine-side wire format (`WIRE`), the files Strata installs (`BUILD`: paths relative to the deploy
> config's `strata.data_dir`, main file sha256), deploy window, measured engine-profile peak, caveats. This page only
> records **how things were measured and when they were decided**; rules and numbers live in the profile (re-measure
> before changing any number there, §6). Engine adapter: `src/local_llm/engines/strata_inkling.py`; auto-update:
> [../design/operations.md](../design/operations.md) §11.
> Host: friday, Mac mini M5 Pro (18-core CPU / 20-core GPU) 64GB, macOS 27.2.0; model files on a Thunderbolt 5 external
> drive (WD_BLACK SN7100 2TB, `/Volumes/Models`).
> Baselines: the previous resident model, 27B 8bit + DFlash 2 [qwen3.8-27b-8bit.md](qwen3.8-27b-8bit.md) (retired
> 2026-11-29); two trials of Qwen3.8-Flash-Next on Strata
> [qwen3.8-flash-next-trial.md](qwen3.8-flash-next-trial.md), [qwen3.8-flash-next-q4-trial.md](qwen3.8-flash-next-q4-trial.md).
> Raw per-item data (JSONL from the same scripts on both sides) and scripts: NAS archive
> `artifacts/work/inkling-switch-20261129/`.

## 1. What the model is, where it is installed

- Thinking Machines Lab's Inkling-2-Mini (released 2026-11-20): looped MoE, 26.4B total / 3.4B active parameters per
  token (48 virtual passes over 24 layers), text + images, OpenAI-compatible tool calls. Natively supported since
  Strata 0.2.19; this repo uses Strata 0.2.23's **SQ-20 v2** (16 KiB-aligned layout, 19.37GB; Strata's catalog
  `strata_control/inkling_family.py` pins the file name and sha256, and the profile's `BUILD.sha256` records the same
  value) + Vision v2 (0.64GB) + a DFlash 2 draft (0.55GB, not attached, §3.3).
- Installation (2026-11-29, `install.sh` was read before running it: it only downloads into the user's home, verifies
  sha256 against the release manifest, then self-checks with the signed feed; no sudo):
  `sh install.sh` -> Terminal 0.2.23 (Control 0.1.70) into `~/.local/share/strata` ->
  `strata install --family inkling-2-mini --model SQ-20 --context 65536 --data-dir /Volumes/Models/strata --set-default-data-dir --host 127.0.0.1
  --port 18090 --no-browser --yes --no-start` (download + prepare only, no server; it also installs the Inkling engine
  `strata-inkling` 0.1.70 metal and sets data_dir in `~/.config/strata/settings.json`). The download took about
  7 minutes (~50MB/s).
- This repo does not use the run config written by Strata setup: `serve engine` writes
  `~/.local/share/strata/install/local-llm-inkling-2-mini-sq20.json` from the profile + deploy config
  (`engines/strata_inkling.py::run_config`), then `execve`s into `serve/server.py` of **the currently active Control**
  (which starts the `strata-inkling` subprocess; which version: `strata_inkling.control_now` -- since Strata 0.2.24 new
  Controls live in `components/control/<version>/` while `terminal/` stays at the originally installed one,
  [../design/operations.md](../design/operations.md) §11). Cold start 8s; 0-2s to ready with a warm page cache.
- Note on external drive + pm2: the node running pm2 needs macOS "Full Disk Access", otherwise engines started by pm2
  hang reading the model (hit on 2026-11-29; pitfall card
  `docs/pitfalls/ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md`).

## 2. Protocol (2026-11-29: read the 0.2.23 source + measured directly against `:18090`)

### 2.1 Thinking fields

The same question ("what is 17*23? answer with the number only"), temperature 0, directly against Strata (with **no**
`reasoning_effort` in the run config):

| Request | Tokens generated | Notes |
|---|---|---|
| only top-level `enable_thinking: false` (how our client turns thinking off) | 76 | **thinks anyway** (top-level `enable_thinking` is not read) |
| nothing given (our server semantics = no thinking) | 76 | thinks at the server default **low** (startup log: `thinking level: low (the Inkling default, no reasoning_effort in the config…)`) |
| `chat_template_kwargs.enable_thinking: false` | 3 | off |
| `reasoning_effort: none` | 3 | off |
| `reasoning_effort: minimal` / `low` / `medium` | 76 / 76 / 76 | on (all three equally long on this question) |
| `reasoning_effort: high` / `xhigh` | 83 / 83 | on |
| `enable_thinking: false` + `reasoning_effort: medium` | 76 | on (the top-level switch is ignored; the effort decides) |

- => The caller-side contract is unchanged (`THINKING`: top-level switch + effort, neither given = off); the proxy
  rewrites per `WIRE` (`models.engine_body`, only on `config.THINKING_WIRE_PATHS`), and the run config additionally
  sets `reasoning_effort: "none"` to cover paths that are not translated (the startup log becomes
  `thinking level: none (reasoning_effort in the config…)`).
  Pitfall card `docs/pitfalls/models/strata-ignores-top-level-enable-thinking.md`.
- Full suite through the proxy (translation active): every thinking-off item had 0 characters of `reasoning_content`;
  with `medium`, the two reasoning questions thought 621 / 3,923 characters and were answered correctly.
- Valid levels: Strata accepts none / minimal / low / medium / high / xhigh / max (and numbers 0-0.99); the
  capabilities given to callers are the profile's `THINKING.efforts` (without none / max).

### 2.2 Other

- `/health`: `{"status": "ok", "loaded": true, "service": "strata", "max_context": 65536, "images": true, "api_key": …}`;
  readiness rule `strata_inkling.is_ready`.
- Key: env `STRATA_API_KEY` (once set, `/v1/*` requires Bearer, `/health` does not); never on the command line. The
  `model` field in requests can be anything (models are not switched by name).
- **Structured output**: `response_format: {type: json_schema}` followed the schema on all three tasks (27B's mlx-vlm +
  DFlash 2 reported `Structured response_format is not supported with speculative decoding.` in the stream).
- One request at a time (`--parallel 1`; the queue lives in the proxy, same as 27B). Strata's session prefix cache is
  in memory and never written to disk (`--slot-save-path` not enabled).
- Neither the engine log nor the server log contains prompt text (after the full suite, grepping for unique strings
  from the materials found 0 hits).

## 3. Speed and memory (same scripts and materials on both sides; cold = random marker before the system prompt; temperature 0, thinking off, output cap 400)

27B = production engine through friday's proxy at batch priority (queued with real traffic; 2026-11-29 19:00-19:40);
Inkling = exclusive during a maintenance window (27B stopped), through this repo's proxy (new code, a temporary
loopback instance) -> Strata. Token counts are from each model's own tokenizer (the same material is 17-29% more
tokens on Inkling).

### 3.1 Speed

| Case | 27B 8bit + DFlash 2 | Inkling SQ-20 |
|---|---|---|
| Short prompt, story in Chinese: first token · decode tok/s · end-to-end | 0.8-1.0s · 10.7 / 11.1 · 25-28s | **0.38-0.42s · 37.0 / 37.2 · 11s** |
| 4K (27B 4,626 / Inkling 5,768 tokens): first token · prefill · decode · end-to-end | 11.4 / 12.2s · 379-406 tok/s · 16.5 / 18.2 · 34-36s | **5.3 / 5.5s · 1,054-1,097 · 35.2 · 16.6-16.8s** |
| 38K (37,795 / 44,444 tokens): first token · prefill · decode · end-to-end | 137.7s (cold) · 275 · 14.6 / 15.4 · 165s | **50.0 / 51.4s · 864-890 · 29.3 · 64-65s** |
| 42K (42,711 / 50,214 tokens, 64K window): first token · prefill · decode · end-to-end | 128.8 / 131.7s · 324-332 · 14.0 / 14.3 · 157-160s | **60.8 / 60.9s · 824-826 · 28.6 · 75s** |
| Multi-turn, second turn (14.6K / 18.8K prefix cache hit): first token | 0.93s (hit 14,585) | **0.39s (hit 18,877)** |
| 10 function-writing tasks total / 10 tool tasks total (end-to-end) | 161s / 40s | 103s / 33s |
| 18 tool-judgment tasks total | 195s (up to 8 turns) | 109s (up to 4 turns) |

- Decode is 2.0-3.5x faster, long-input first token 2.1-2.7x faster (prefill 2.5-3.2x faster per token). The 27B's
  second 38K run with a 38s first token was an APC hit on 26,624 tokens, so it does not count as cold.

### 3.2 Memory (64K window; sampled every 2s, `vm_stat` + `footprint`)

| Item | 27B | Inkling |
|---|---|---|
| Engine process `phys_footprint` peak | 49.9GB (the 30K-42K items in this run) | 4.9GB (**excludes the model**, see below) |
| System wired | 3.3GB | 25.2GB idle, 27.5GB with a 50K input (2.95GB with no engine) |
| **Engine's real usage** (profile `peak_gb`) | 49.5GB (profile) | 22.6GB idle, peak **25.0GB** |
| swap · compressor · lowest memory level | 0 · - · - | 0 · 0.27GB, not growing · 55 |

- **Why footprint cannot be used**: Strata mmaps the model file and hands it to the GPU as wired memory, which is not
  counted in the process's `phys_footprint` (`vmmap`: mapped file 18.1GB virtual, only 9MB resident under the process;
  `IOAccelerator (graphics)` 4.1GB is KV / intermediates, also wired). => The Strata profile's peak = wired delta + the
  non-wired part of the footprint. Recording the footprint would make a caller's memory budget (which deducts the
  profile's `peak_gb`) 20GB too small. Re-measure per §6 after changing the Strata version / window.
- **Both models cannot be in memory at once**: on 2026-11-29 18:21, loading Inkling (32K window) while 27B was
  resident grew swap by 4GB within 7 seconds, the compressor went 6 -> 25GB, the memory level dropped to 25, and the
  memory guard stopped Inkling on the spot (27B was unaffected). A shorter window does not help (the model alone is
  19.4GB resident) => comparisons / profile switches can only be done exclusively in a maintenance window.

### 3.3 DFlash 2 draft (Strata 0.2.23 enables it by default only on M5 Max)

Run config `drafting: dflash2` (engine started with `--draft dflash2 --draft-beam 1 --draft-adapt`), same batch: short
prompt 37.4, 4K 35.4, 38K 29.3, 42K 28.7 tok/s; median decode for function / tool tasks 37.3 / 38.0 (without draft
37.1 / 38.0); all 20 tasks pass => no measurable speedup on M5 Pro, so the resident profile does not attach it
(profile `strata-metal`).

## 4. Quality (same 95 items on both sides; thinking off unless noted)

| Group | 27B | Inkling | Notes |
|---|---|---|---|
| 10 function-writing tasks (the E3/E4 set, hidden tests run) | 9/10 (get_path) | **10/10** | |
| 10 tool-call tasks (single turn, checking call name / arguments) | 10/10 | 10/10 | |
| 18 tool-judgment tasks (the 12 from the Q4 follow-up §5.3 + 6 failure-type tasks; 16 tools, 6 with side effects) | 17/18 (since-filter: 8 turns, 16 calls, no answer) | 17/18 (error-count answered 384.4, expected 384) | 0 hard violations on both sides; Inkling answered every task within 4 turns -- the Flash-Next behavior of "calling tools aimlessly without finishing" did not occur |
| Vision: 16 digit images (incl. 4 with repeated / adjacent digits) | **16/16** exact | 14/16 (227711 -> 22771; 3355770 -> 3355777033557770) + 330820 repeated once | -> caveats |
| Vision: 7 screenshot Q&A | **7/7** | 6/7 (code screenshot answered 11, expected 45; Q4 Flash also got this one wrong) | |
| 8 Chinese-language tasks (extraction / date arithmetic / classification / rewriting / reading / translation + 2 with thinking on) | 7/8 (date arithmetic wrong) | 7/8 (date arithmetic wrong) | both got the two thinking tasks right; Inkling thought longer (3,923 / 621 characters) |
| 6 JSON tasks (3 with `response_format` json_schema + 3 by prompt only) | 3/6 (json_schema unsupported by the engine) | **6/6** | |
| 5 Gideon-typical calls (short system-bot reply, long-document Q&A, email extraction, image description, Chinese receipt) | 5/5 | 5/5 | end-to-end Inkling 15s vs 32s |

- **The client's token estimate is still conservative enough** (`context.estimate_tokens` is calibrated on Qwen):
  estimate / actual Inkling tokens = session transcript 1.23, pm2 log 1.28, English transcript 1.23, Chinese manual
  1.12, Python source 1.19, git log 1.43 -- all >= 1; images estimated with the Qwen formula at 366 / 450 / 382 / 478 /
  882 were actually 256 / 302 / 259 / 339 / 579 on Inkling.
  => No client change needed; but callers that sized material budgets "by engine-reported token counts" get 17-29%
  more tokens for the same material on Inkling (caveats).

## 5. Decision history

| Date | Decision | Basis |
|---|---|---|
| 2026-11-29 | Switch to Inkling-2-Mini with Strata auto-updating; first compare side by side without affecting production, switch once tests pass, then remove Qwen | migration task |
| 2026-11-29 | Side-by-side is impossible (§3.2) => measure 27B through the production proxy at batch priority, and Inkling exclusively in a maintenance window (19:42-20:05, 23 minutes of downtime) | §3.2 |
| 2026-11-29 | Passed, switched production: 2-3.5x faster across the board, half the memory (25 vs 49.5GB), better at function writing / JSON schema, on par for tools / judgment / Chinese / Gideon-typical calls; slightly worse vision (recorded in caveats) | §3 / §4 |
| 2026-11-29 | Resident profile without DFlash 2 (no speedup on M5 Pro); window 64K (Gideon usage p50 20K, max 47.6K Qwen tokens ~ 56K Inkling tokens) | §3.3 |

## 6. How to measure (follow this before changing numbers in the profile)

- **Speed / quality**: run the same script on both sides (NAS archive
  `artifacts/work/inkling-switch-20261129/harness/compare.py`: `--target qwen` through the proxy at batch priority,
  `--target inkling-proxy` through a temporary loopback proxy -> Strata). After changing the engine version, rerun at
  least speed + function writing + tools + judgment + vision.
- **A profile's peak**: never use `phys_footprint` (§3.2). Before starting the engine read `Pages wired down` from
  `vm_stat` (baseline), run one long input close to the window, and sample wired plus the engine process tree's
  footprint / `IOAccelerator (graphics)` every 2s -> peak = max(wired - baseline + footprint - IOAccelerator).
  `serve bench` currently reports only the process-tree footprint (`probe.tree_footprint_bytes`), which is too small
  for Strata; wired must be computed separately.
- **Thinking fields**: before changing `THINKING` / `WIRE`, redo §2.1 directly against the engine (at least: does
  top-level `enable_thinking:false` think, does sending nothing think, is `none` really off).
  The auto-updater runs `strataupdate.smoke` after every upgrade (thinking off really does not think, thinking on
  does, tools, vision, JSON).
