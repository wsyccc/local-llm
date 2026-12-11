# Qwen3.8-Flash-Next (Strata, IQ3_S) trial -- 2026-11-01 on friday, measurements for "should we replace 27B" (not in production)

> **Status**: an authorized **temporary low-bit trial**; 27B was restored afterwards.
> The production standard is unchanged: 27B 8-bit + DFlash 2 ([qwen3.8-27b-8bit.md](qwen3.8-27b-8bit.md)). Whether to
> switch is decided from this page; switching = a separate production-switch step (§7), never done inside this trial.
> **No model profile**: this repo has no `src/local_llm/models/*.py` / engine adapter for this model; the numbers here
> are from this one trial. To actually switch, first create a profile and move the needed numbers into it (rule 4);
> this page keeps only the process and decision history.
> Per-item data and reproduction scripts were deleted by design, keeping only this page and the NAS report
> `artifacts/work/flashnext-trial-20261101/REPORT.md`; this page is authoritative for the numbers. The 4-bit
> (UD-Q4_K_XL) follow-up is in [qwen3.8-flash-next-q4-trial.md](qwen3.8-flash-next-q4-trial.md).
> 27B numbers were measured on the production engine (batch priority, queued with real traffic); Flash numbers were
> measured exclusively in a maintenance window.

## 1. What was installed, how it was started (friday: Mac mini M5 Pro 64GB, macOS 27.0.1)

- **Strata** (github.com/Niko1221/Strata, MIT): Terminal 0.2.9 (Control / engine component 0.1.55,
  `macos-arm64-metal`). The official Mac entry point = `install.sh` (read first: it only unpacks into
  `~/.local/share/strata`, checks sha256 against the release's `SHA256SUMS.txt`, then self-checks with the signed feed;
  no sudo) -> `strata update --no-control` installs the engine component -> `strata install --family qwen --model IQ3_S
  --context 32768 --data-dir ~/models/strata --host 127.0.0.1 --port 8080 --no-browser --yes --no-start` (download +
  preprocessing only, no server; 27B kept running as usual).
- **Files**: two shards in `~/models/strata/models/IQ3_S/` (54.8GB main file + 28.8GB n-gram table) + vision mmproj
  0.9GB + pack 1.4GB ~ 81GB; download about 13 minutes (~110MB/s).
- **Start / stop**: `strata launch --family qwen --model IQ3_S --context 32k --data-dir ~/models/strata --access local --port 8080 --no-tui --yes`
  (cold start 41s, of which filling the expert arena from SSD took 4.9s) / `strata launch --stop`.
- **Profile Strata picks automatically** (rules in its `strata_control/mac_fit.py`): on a 64GB machine IQ3_S needs
  ~63GB > the 48GB it gives Metal => **experts streamed from SSD**, **no MTP draft layer** (on streaming machines below
  96GB one token at a time is faster), 1024 tokens per prompt chunk, vision on the GPU (+1.2GB). Engine log: arena
  32.9GB (14,981 of 24,576 experts resident), planned resident 41.2GB = cap (68.7GB, leaving 27.5GB for macOS and the
  file cache), the whole arena mlocked.
- **Expert streaming copy** (`<main file>.experts`, 46.8GiB): written only by the source installer (not by the
  Terminal / App path); for an extra test this trial wrote one with its `metal/tools/stream_experts.py` (104s,
  verified expert by expert with `--verify`). The engine uses it when present; `STRATA_METAL_CONTIG=0` turns it off.

## 2. Protocol differences (must be handled for a real switch; measured 2026-11-01 directly against Strata :8080)

| Item | Current 27B (mlx-vlm 0.7.9) | Strata 0.1.55 |
|---|---|---|
| Thinking off | top-level `enable_thinking:false`; neither field = no thinking | **top-level `enable_thinking` is not read**; nothing given = template default xhigh thinking; accepts only `reasoning_effort: none/low/medium/high` (high = xhigh) or `chat_template_kwargs.enable_thinking` |
| `chat_template_kwargs` | ignored (pitfall card `client/chat-template-kwargs-is-ignored-by-the-engine.md`) | read |
| Capabilities endpoint | the proxy's `/v1/capabilities`, computed from the profile | none (only `/health` `/v1/models` `/props`) |
| Window | 64K | fixed at startup; 32K recommended below 96GB (64K was measured to start, §3) |
| Concurrency | speculative decoding is serial, queue in the proxy | also one at a time (FIFO, `--parallel` not ported to Mac) |

- Measured: the same question ("17*23") with only top-level `enable_thinking:false` -> 50 tokens (with 105 characters
  of thinking); nothing given -> also 50; `chat_template_kwargs` off -> 4 tokens, no thinking.
  => If our client / callers were sent through unchanged, **every "thinking off" request would think at xhigh on
  Strata** (slow, and the output budget gets eaten by thinking). In the trial a temporary local shim translated the
  top-level field into `reasoning_effort` and supplied a capabilities table, so that the caller's production code
  paths (card summarization, document-ingestion drafting) could run on Flash unchanged.
- Streaming SSE: `reasoning_content` / `content` / streamed `tool_calls` / final-chunk `usage` / `[DONE]` are all
  present and match the current client (union-typed parameters not tested).

## 3. Speed (same scripts and materials; random marker as prefix = cold; temperature 0, thinking off, output cap 400)

| Case | 27B 8bit + DFlash 2 | Flash IQ3_S (official config) | Flash IQ3_S + expert copy |
|---|---|---|---|
| Short prompt, story in Chinese: decode tok/s | 10.9 / 11.0 | 27.6 / 29.6; 19.4 at load 11 | 15.7-25.5 (load 5-11) |
| 4K (4,079 tokens): first token · prefill | 10.5 / 10.9s · 375-389 tok/s | 13.8 / 13.9s · 294-295 | 12.3s · 331 |
| 4K: decode | 17.1 / 17.8 | 21.3 / 21.5 | 22.4 |
| 30K (30,162 tokens): first token · prefill | 83.8 / 88.1s · 343-360 | 94.0 / 98.4s · 307-321 | 79.9s · 378 |
| 30K: decode | 14.0 / 14.3 | 25.4 / 25.9 | 20.6 |
| 64K window, 42.4K tokens: first token · decode | 139.2s · 13.0 (2026-10-22, 42,712 tokens) | - | 106.5s (398 tok/s) · 22.8 |
| Multi-turn second turn (10.5K prefix cache hit): first token | 1.15s (hit 10,512) | 0.92s (hit 10,585) | - |
| Engine memory (phys_footprint) | 33-35GB idle, 47.2GB peak at 30K | 38.3-38.9GB (resident 40.9, including the pinned arena) + vision 1.2 | 35.1-35.2GB |
| swap | 0 | 0 | 0 |
| SSD reads by the engine process | 0 | short prompt 13GB · 4K 91-94GB · 30K 521-527GB | 4K 79GB · 30K 428GB · 42K 627GB |

- **Flash decode fluctuates with expert hits and CPU load**: when streaming, missed experts are read from SSD and part
  of the work runs on the CPU (16 expert workers). The first two short-prompt runs gave 27.6-29.6 tok/s; later runs,
  while other jobs on the host were running pytest (load avg 5-11), gave 15.7-25.5; 27B runs entirely on the GPU and
  gave 10.9-11.0 both times.
- **Prefill is read-heavy**: every 1024-token chunk passes through the missed experts => one 30K request reads about
  0.5TB from SSD (~5GB/s; reads do not wear the SSD, but SSD bandwidth is saturated for that minute and more).
- **Expert copy**: prefill +12% (4K) / +18-23% (30K), 30K first token 79.9s beats 27B; no stable decode improvement
  (drowned out by CPU load).
- **Free memory at engine start decides the arena size**: starting right after writing the 47GB copy, with the file
  cache occupied, the arena got only 16GB (4K first token 16.2s, short prompt 22.5 tok/s); a later start got 28-33GB
  again. In production, leave enough memory before starting the engine, or pin it with `STRATA_METAL_ARENA_GB`.
- 64K: total usage is still capped at 41.2GB; the KV grows and the arena shrinks to 28.3GB. Gideon's requests are
  p90 34K, max 42K (friday usage logs over 3 days) => a 32K window does not fit; a real switch needs at least 64K.

## 4. Quality (the same batch of real work; Flash through the shim, 27B through the current proxy)

| Group | 27B | Flash IQ3_S | Notes |
|---|---|---|---|
| 10 function-writing tasks (hidden tests, the E3/E4 set) | 9/10 (get_path) | 9/10 (roman_to_int: hit the 1,500-token cap, code block not closed) | thinking off |
| 10 tool-call tasks (single turn, the E3/E4 set) | 10/10 | 10/10 | |
| 12 tool-judgment tasks (multi-turn fake tools, deterministic answers) | 12/12 | 11/12 ("settle pending first, then pay 1,450": called 10 unrelated tools in a row, no answer after 7 turns) | the same 12 tasks are listed in the Q4 follow-up §5.3 |
| Vision: 12 digit images · 7 screenshot Q&A | 12 exact · 7/7 | 11 + 1 with one digit wrong (148301 -> 149301) · 7/7 | |

**Card summarization** (the caller's production summarization prompt and validation; 12 real board cards, same seed
as the 11-01 Sonnet / Opus evaluation; the same Opus reference; blind review by codex gpt-6.1-sol / high, A / B
randomized):

| Blind review against Opus | 27B | Flash |
|---|---|---|
| Faithful / coverage / useful (writer vs Opus) | 2.50 / 3.25 / 2.92 vs 4.17 / 4.25 / 4.50 | 3.00 / 3.00 / 3.00 vs 4.33 / 4.25 / 4.58 |
| Reviewer picks writer / Opus | 0 / 12 | 0 / 12 |
| Pairs with fabrication (faithful <= 2) | 7 | 3 |
| Errors / omissions flagged by the reviewer | 29 / 66 | 23 / 72 |
| Numbers not present in the source | 0 | 0 |
| Writer time p50 / max | 88s / 137s (first half queued with other tests) | 57s / 86s |

- Head-to-head (27B draft vs Flash draft of the same card, 12 pairs, codex blind review): **Flash picked 7, 27B 5**;
  faithful 3.42 vs 2.92, coverage 3.58 vs 3.75, useful 3.42 vs 3.33; errors 19 vs 25, omissions 57 vs 54.
- Typical errors are the same on both sides: stating speculation / proposals as settled (e.g. writing "B2 was enabled
  then disabled" as definite history). Flash fabricates somewhat less, but is still a tier below Opus => card
  summaries keep using Claude.

**Supplier-conversation note drafting** (the caller's document-ingestion pipeline `ab-think leg`, thinking medium, small
batches; 16 raw vendor conversations; each card checked by codex at high effort using the ingestion pipeline's error
taxonomy, without being told who wrote it):

| Item | 27B (today, same code) | 27B (10-26, same source batch) | Flash IQ3_S |
|---|---|---|---|
| Drafts done / cards / truncated | 16 / 14 / 0 | 16 / 14 / 0 | 16 / 12 / 0 |
| Batch time p50 / max (s) | 204 / 211 (wall clock, queued with real traffic after restore) | engine time 178 / 385 (both callers combined, queueing excluded) | 161 / 164 (exclusive, no queue) |
| Thinking tokens p50 / max | 4,933 / 5,937 | - | 2,902 / 4,250 |
| Cards with errors · error types (codex) | 3 cards · over-inference 4 | 4 cards · over-inference 5 | 4 cards · over-inference 6 |
| Number / unit / period / subject / staleness errors | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| Missed items (listed by codex) | 5 | 7 | 7 |

- Calibration: the human review of the 10-26 batch recorded only 1 card with errors, codex 4 => codex is stricter; all
  three legs are compared with the same reviewer.
- The three legs' errors are nearly the same set (conditional statements written as unconditional, single cases
  generalized; source details are work material and omitted from the public version). Flash uses ~40% fewer thinking
  tokens and is ~20% faster per batch.

## 5. Maintenance window and resources

- Window: 16:23:04 `pm2 stop local-llm-engine` (proxy kept) -> 17:12:26 `pm2 delete` + `pm2 start` with a clean env
  (operations.md §1.1) -> ready within 15s; about 50 minutes of downtime. Gideon sent 12 requests in the meantime
  (16:30-16:35), all got 503; it had not come back yet by the time this was written.
- After restore: `serve check` 7/7 OK, `serve pm2-env` clean for both apps, `/v1/capabilities` 200 (27B / vlm-dflash2
  / 64K), one work-side request 200.
- Memory: with Flash running it pinned a 33GB arena, 41GB in total; during the card run the compressor peaked at 9GB
  and the lowest available-memory level was 24 (27B at 30K: lowest 19); no swap on either side.
- Disk: IQ3_S complete ~ 81GB + expert copy 47GB under `~/models/strata/`; deleted the same day (together with the
  Strata install).

## 6. Conclusion (input for the decision)

- **Speed**: Flash decodes clearly faster (short outputs 1.4-2.7x, 4K 1.2-1.3x, 30K-42K 1.4-1.8x); prefill is mixed
  (4K 12-24% slower; 30K official config 7-15% slower, with the expert copy 5-10% faster); 42K long-input first token
  106s vs 139s.
  Cost: each long prompt reads on the order of 0.5TB from SSD and is very sensitive to CPU load (short outputs dropped
  to 16 tok/s on friday while other jobs ran pytest).
- **Quality**: on these real tasks Flash IQ3_S >= 27B: card summaries fabricate less than half as often (3 vs 7 / 12),
  head-to-head blind review 7 : 5; tools, function writing and vision are on par; supplier-note drafting is comparable
  (only over-inference remains: 27B 3 / 14 cards, Flash 4 / 12; missed items 5 vs 7). Note: one tool-judgment task fell
  into a loop of aimless tool calls -- agents need a turn limit (the existing tool loop has one).
- **Not free**: switching requires the work in §7 (thinking-field translation matters most; without it every
  thinking-off request thinks); Strata is a third-party engine with very frequent releases (0.2.7 / 0.2.8 / 0.2.9 =
  10-27 / 10-29 / 10-31); on a 64GB machine it can only run in streaming mode, without MTP / DFlash.
- **UD-Q4_K_XL not tested**: `strata launch --family unsloth --model UD-Q4_K_XL --plan` only reports "download 5.2GB
  draft layer" -- the Terminal cannot repack Unsloth shards on a Mac (`setup.py`'s Mac Control mode only accepts qwen /
  gyro), so the source installer is required (build the engine locally + download ~111GB + repack 82.6GB); the 189GB
  free was not enough without first deleting the expert copy, and it needs another maintenance window.
  -> Decided to test 4-bit directly; done the same evening: [qwen3.8-flash-next-q4-trial.md](qwen3.8-flash-next-q4-trial.md).

## 7. If the switch is approved: production work required (not done in this trial)

1. Engine adapter `src/local_llm/engines/strata.py` (start command, readiness rule, `/health`) + model profile
   `src/local_llm/models/qwen3_8_flash_next_iq3_s.py` (window, thinking fields = `reasoning_effort` / `none`, caveats,
   measured peak) + point the deploy config at it.
2. The proxy translates the caller's top-level `enable_thinking` into Strata's form (or the client sends per the
   capabilities table); the capabilities endpoint keeps computing from the profile; the health check watches the
   `strata` process and the arena.
3. Window 64K (Gideon needs it); leave enough memory before starting the engine (or pin `STRATA_METAL_ARENA_GB`);
   decide on the expert copy (47GB more disk, prefill +12-23%).
4. Re-run the shadow comparison with Flash Next.
