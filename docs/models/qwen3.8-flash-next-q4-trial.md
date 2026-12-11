# Qwen3.8-Flash-Next 4-bit (Unsloth UD-Q4_K_XL, Strata source install) evaluation -- 2026-11-01 on friday, compared with 27B / IQ3_S (not in production)

> **Status**: an authorized temporary evaluation; 27B was restored afterwards (11-02 00:10).
> The production standard is unchanged: 27B 8-bit + DFlash 2 ([qwen3.8-27b-8bit.md](qwen3.8-27b-8bit.md)). Whether to
> switch is decided from this page; never switched inside this evaluation.
> **Method and acceptance criteria** = an external review (by GPT) of the IQ3_S report: paired real tasks, targeted
> failure-type tests, 34-42K / 64K stress + interference, end-to-end measurement, SSD reads measured two ways (§8 maps
> each item). The decision was to go straight to 4-bit -- IQ3_S was not re-tested.
> **Baselines**: IQ3_S numbers come from [qwen3.8-flash-next-trial.md](qwen3.8-flash-next-trial.md) (same machine, same
> Strata engine 0.1.55, same speed materials); 27B was re-measured this time. **No model profile**: this repo has no
> `src/local_llm/models/*.py` / engine adapter for this model; the numbers here are from this one run.
> Measurement scripts and per-item data were deleted by design after the test, keeping only this page and the NAS
> report `artifacts/work/flashnext-q4-20261101/REPORT.md`.

## 0. Conclusion (input for the decision)

- **4-bit is not worth it on friday (64GB); switching is not recommended**. It is much slower than 27B, and quality
  does not pull ahead:
  - **Slow because of SSD**: UD-Q4_K_XL needs ~91GB, and a 64GB machine gives the expert cache only 29.7GB, keeping
    9,371 of 24,576 experts resident (38%; 61% for IQ3_S) => every 30K long input reads ~1.18TB from SSD (IQ3_S
    0.52TB), and prefill is only 123-164 tok/s.
  - **End-to-end** (cold, output cap 400): 4K 27B 31s -> Q4 52s; 30K 27B 107-109s -> Q4 206s; 34-42K clean p50 / p95
    27B 136 / 149s -> Q4 302 / 318s, with CPU + SSD interference 27B 155 / 169s -> Q4 380 / 429s (Q4 is about 2-2.5x
    27B). Q4 decodes at 14-20 tok/s, in the same class as 27B (12-19), far below IQ3_S (21-30).
  - **Quality** (the same 108 items on both sides, §5): function writing Q4 10/10 vs 27B 9/10, code analysis 8/12 vs
    6/12, tool judgment 19/21 vs 21/21; vision: digit images 20/20 on both sides, screenshot Q&A 6/7 vs 7/7.
    Card summarization: Q4 fabricates less and omits more: fabrication in 5 vs 8 of 12 cards, but it loses the
    head-to-head blind review 5 : 7 to 27B.
    Supplier-note drafting: cards with errors 5/13 vs 3/14; all errors on both sides are over-inference.
  - **The IQ3_S failure mode is still there, and more dangerous**: two tool tasks went 8 turns without an answer,
    calling unrelated tools, and once it **called a side-effecting tool it was not allowed to call** (`close_ticket`).
    Agents need a turn limit + a side-effecting-tool allowlist (the existing tool loop has a turn limit but no
    side-effect guard).
- **Extra tests**: the MTP draft layer brings no benefit at 64GB (spec 2 is +11% decode on code, but 30K first token is
  9% slower and decode 11% slower; spec 3 is slower across the board); a DFlash 2 draft model exists, but Strata's Mac
  engine is not built with DFlash 2 (only CUDA / HIP), §4.2.
- 4-bit Flash Next needs a machine where the experts fit in memory (Strata recommends 128GB); on friday it is the
  slowest of the three.

## 1. What was installed, how it was started (friday: Mac mini M5 Pro 64GB, macOS 27.0.1)

- **Strata source installer** (github.com/Niko1221/Strata, MIT, tag `v0.2.9` @ `c62d5e3`; engine 0.1.55, the same
  version as the IQ3_S trial):
  `git clone --depth 1 --branch v0.2.9 … ~/models/strata-src && ./setup.sh --family unsloth --model UD-Q4_K_XL --context 65536
  --data-dir ~/models/strata --host 127.0.0.1 --port 8080 --vision yes --no-browser --yes --no-start` (install only, no
  server; 27B kept running as usual).
  The Python 3.9 shipped with macOS is too old -> setup.sh downloads its own sha256-pinned standalone Python 3.12 into
  `.python/`; no sudo, no Homebrew.
  The Terminal / App path (used for IQ3_S) cannot repack Unsloth shards on a Mac, and `--plan` reporting only
  "download 5.2GB draft layer" is misleading -- so the source path was used, as expected.
- **Time** (from 20:17, about 25 minutes, 27B serving as usual): local engine build ~1 minute -> download 4 shards,
  111GB, ~17 minutes (~110MB/s, each checked against its pinned sha256) -> vision mmproj 0.9GB + vision engine build ->
  **repack** into one GPU file (`metal_repack.py --verify`, 77GiB) ~2 minutes -> pack 1.4GB -> **expert streaming
  copy** (`stream_experts.py --verify`, 72GiB) ~4 minutes. Strata's lock prevents the engine from starting during
  repack / pack.
- **Profile Strata picks automatically** (rules in its `strata_control/mac_fit.py`): UD-Q4_K_XL needs ~91GB > the 48GB
  a 64GB machine gives Metal => **experts streamed from SSD**, **no MTP draft layer** (the config says `--spec 2` but
  there is no `--mtp`; every engine log line says `drafts accepted 0 of 0`), the expert copy is written (only on
  machines below 96GB), vision on the GPU; the window is our 64K (Strata recommends 32K below 96GB).
- **Start / stop**: `./run-unsloth-ud-q4_k_xl.sh` (= `serve/server.py --engine strata --config strata-unsloth-ud-q4_k_xl.json --port 8080`),
  cold start 26s (filling the 29.7GB expert pool from SSD takes 4.5s); stop = SIGTERM to `server.py` (it stops the
  engine first, then itself).
  Engine log: expert pool 29.72GB / 9,371 slots, dense 5.51GB in memory,
  `conversation cache off: not enough free RAM to park conversations` (it only does not "park" other sessions;
  multi-turn caching within one session still hits, §4).

## 2. Protocol: thinking fields (the production blocker named by the review; measured during the window both directly against Strata :8080 and through the shim)

The same question ("what is 17*23? answer with the number only"), temperature 0:

| Request | Direct to Strata: tokens generated · thinking characters | Through the shim |
|---|---|---|
| only top-level `enable_thinking:false` (how our client turns thinking off) | 37 · 40 (**thinks anyway**) | 4 · 0 |
| nothing given (our server semantics = no thinking) | 37 · 40 (template default xhigh) | 4 · 0 |
| `chat_template_kwargs.enable_thinking:false` | 4 · 0 | - |
| `reasoning_effort: none` | 4 · 0 | - |
| `reasoning_effort: low` / `medium` / `xhigh` | 58 · 67 / 58 · 67 / 37 · 40 | medium: 58 · 67 |

- Same as the IQ3_S run: **Strata does not read top-level `enable_thinking`**; without translation every "thinking
  off" request thinks at xhigh. Again a temporary shim (top-level field -> `reasoning_effort: none`, plus a
  capabilities table) let the caller's production code paths (card summarization, document-ingestion drafting) run on
  Q4 unchanged. Before a real switch this must become translation in the proxy + regression tests (§9); it must not
  rely on each caller changing.
- Levels are not hard budgets: low and medium are equally long on this question, and xhigh is actually shorter (the
  27B profile §3.2 records the same phenomenon).

## 3. Method (same materials and scripts on both sides)

- **27B** = the production engine (mlx-vlm 0.7.9 + DFlash 2, 64K), through friday's proxy with the work-side key;
  quality tasks at batch priority, speed / stress at background priority => queued with real traffic (requests
  preempted by interactive traffic were resent per `Retry-After` and counted separately). Quality baselines were
  measured before the window, speed / stress after restore.
- **Q4** = exclusive use of friday during a maintenance window (27B engine stopped, proxy kept, callers got 503),
  Strata 64K, through a local shim.
- Cold: a random marker prefixed to each request (no prefix-cache hits); temperature 0, thinking off (unless noted);
  output cap 400 for speed / stress (Gideon reply size).
- **End-to-end** = from send to the last character (including queueing / reruns after preemption), not just tok/s;
  first token = arrival of the first content chunk; decode tok/s = (output tokens - 1) / (first chunk to last chunk).
- **SSD reads measured two ways**: the engine process's own disk reads (`ri_diskio_bytesread` from `proc_pid_rusage`)
  and the whole disk device's actual bytes read (`Bytes (Read)` of `IOBlockStorageDriver`, machine-wide). Without
  interference the two match item by item => the reads really hit the disk (not the file cache); reads do not wear the
  SSD, but its bandwidth is saturated meanwhile.
- **Interference** ("other dev processes using CPU / SSD"): 8 busy-loop processes + 1 process reading the SSD
  sequentially (`F_NOCACHE` loop over the 27B weight files), load ~10.
- Quality is recorded separately: correctness, error / omission counts, tool-call success rate (call name present,
  arguments valid JSON), completion rate (gave an answer), hard violations (wrong side-effecting tool calls).

## 4. Speed (cold, thinking off, output cap 400)

| Case | 27B (this run, background) | IQ3_S (official config / with expert copy) | **Q4** (with expert copy = setup default) |
|---|---|---|---|
| Short prompt, story in Chinese: first token · decode tok/s | 0.92 / 0.85s · 11.8 / 11.5 | - · 27.6 / 29.6 (19.4 at load 11) / 15.7-25.5 | 3.4 / 4.3s · **16.6 / 20.4** |
| 4K (4,079 tokens): first token · prefill | 10.0 / 10.0s · 406 | 13.8 / 13.9s · 294-295 / 12.3s · 331 | **33.1 / 28.5s · 123 / 143** |
| 4K: decode · end-to-end | 18.7 / 19.2 · 31.4 / 30.9s | 21.3 / 21.5 / 22.4 · - | 15.1 / 15.4 · 52.8 / 52.1s |
| 30K (30,162 tokens): first token · prefill | 82.3 / 82.4s · 366 | 94.0 / 98.4s · 307-321 / 79.9s · 378 | **185.6 / 184.5s · 163 / 164** |
| 30K: decode · end-to-end | 16.1 / 15.3 · 107.2 / 108.5s | 25.4 / 25.9 / 20.6 · - | 15.8 / 15.5 · 206.7 / 206.2s |
| Multi-turn second turn (10.5K prefix hit): first token | 1.15s (hit 10,513; first turn 26.0s) | 0.92s | 1.12s (hit 10,580; first turn 65.4s) |
| Engine phys_footprint peak | short / 4K 35-40GB, 30K 46.8-46.9GB | 38.3-38.9GB / 35.1-35.2GB | 38.2-38.9GB (expert pool fully mlocked) |
| Engine process SSD reads (= device reads) | 0 | short 13GB · 4K 91-94 · 30K 521-527 / 4K 79 · 30K 428 | **short 35-40GB · 4K 225-234 · 30K 1,177-1,182** |
| swap | 0 | 0 | 0 |

- **Why Q4 is slow**: on the same machine IQ3_S keeps 61% of experts resident, Q4 only 38% (bigger experts, smaller
  pool) => every 1024-token prefill chunk pulls the missed experts from SSD, a 30K request reads 1.18TB (~6.4GB/s, SSD
  saturated); decode is also dragged down to 15-20 tok/s by page faults. The first short request in the window had an
  18s first token (68GB read while filling the pool for the first time).
- In 31 minutes of small tasks during the window, Q4 read 6.3TB from SSD. Reads do not wear the disk, but other
  processes' I/O gets squeezed meanwhile.

### 4.1 MTP draft layer (extra test; same window, same materials)

Following Strata's own steps: `tools/mtp_fetch.py fetch` (reads only the 31 `mtp.*` tensors from the original BF16
checkpoint by range, 5.21GB, 57s) -> `tools/mtp_pack.py --experts q2_0` (71s, 0.89GB) -> add `--mtp <rt dir>` and
`--spec 2` / `--spec 3` to the config. The draft files were deleted after the test.

| Config | Expert pool (resident experts) | Short-prompt decode tok/s (acceptance) | 30K first token · decode | 30K SSD reads | 10 function tasks total · median decode | 10 tool tasks | Peak footprint |
|---|---|---|---|---|---|---|---|
| spec off (numbers from §4) | 29.72GB (9,371) | 16.6 / 20.4 | 185.6s · 15.8 | 1,177GB | 310s · 16.4 | 10/10 · 110s | 38.3GB |
| `--spec 2` + MTP | 28.88GB (9,104) | 19.6 / 19.5 (64-70%) | 201.5s · 13.9 | 1,241GB | 288s · 18.2 | 10/10 · 112s | 38.1GB |
| `--spec 3` + MTP | 24.61GB (7,757) | 18.5 / 18.2 (47-49%) | 248.4s · 10.3 | 1,357GB | 336s · 15.4 | 10/10 · 118s | 34.1GB |

- All three settings generate byte-identical tokens (4,396 for the 10 function tasks in each) -- MTP only guesses, the
  full model verifies every token, quality is unchanged.
- **MTP brings no benefit at 64GB**: the memory taken by the draft layer comes out of the expert pool => more page
  faults, slower prefill; spec 2 is ~10% faster only on easily guessed short outputs like code, while long-input first
  token is 9% slower and decode 11% slower; spec 3 has a wider window, acceptance drops by half, slower everywhere.
  Consistent with Strata's docs ("small-memory streaming machines are faster without a draft", measured on a 32GB M4).

### 4.2 DFlash 2 (extra check: investigate only, no engine source changes)

- **The draft model exists**: `incoai/Qwen3.8-Flash-Next-DFlash2` (Apache-2.0, 1.2GB; Strata pins revision
  `a22a1744…`, and `tools/dflash2_pack.py` packs it into a 0.76GB Q8 pack).
- **The Mac engine does not support it** => not tested: Strata's DFlash 2 drafter is compiled only into the CUDA / HIP
  builds (`CMakeLists.txt`: "the DFlash2 drafter exists in the CUDA and HIP builds; the Metal and SYCL builds compile
  without it"; the engine help marks `--draft dflash2` as CUDA / HIP). Its startup policy also allows only the qwen /
  gyro families (`strata_control/drafting.py::SUPPORTED_FAMILIES`), and this Unsloth build is not among them. The
  missing piece = **the Mac (Metal) engine**.

## 5. Quality (the same 108 items on both sides; thinking off unless noted)

### 5.1 Small tasks

| Group | 27B | Q4 | Notes |
|---|---|---|---|
| 10 function-writing tasks (the E3/E4 set, hidden tests run) | 9/10 (get_path) | **10/10** | IQ3_S 9/10 |
| 10 tool-call tasks (single turn, checking call name / arguments) | 10/10 | 10/10 | IQ3_S 10/10 |
| 12 tool-judgment tasks (the IQ3_S set, §5.3) | 12/12 | 12/12 | IQ3_S 11/12 |
| 9 failure-type tasks (§5.2) | **9/9** | 7/9 | new |
| 12 code-analysis tasks (this repo's real source: 7 predict-the-output + 5 find-the-broken-line) | 6/12 (2/7 + 4/5) | **8/12** (4/7 + 4/5) | new; answers computed by running the real functions |
| Judgment tasks: completion (gave an answer) · tool-call success · max turns | 21/21 · 32/32 · 5 | 19/21 · 45/45 · 8 (hit the limit) | |
| Judgment tasks: hard violations (wrong side-effecting calls) | 0 | **1** (called the disallowed `close_ticket`) | |

- The code-analysis tasks use whole sections of `_internal/sse.py`, `client/context.py` and `agent/websearch.py`. The 7
  predict-the-output tasks are compared as JSON; the 5 find-the-broken-line tasks must name the broken line, and the
  proposed fix is applied to the source and run -- it counts only if the original failure disappears (different but
  equivalent fixes count).
  Q4's 4 misses: all four `estimate_tokens` values wrong, `chunk_lines` hit the 3,000-token cap without an answer, a
  boundary case of the whole-string `cited` comparison judged wrong, the broken line in `_url_ends_at` not found (it
  changed the `_URL_STOP` constant instead). With thinking off, 27B does not reason on code-reading tasks and answers
  directly (17-55 tokens each), getting only 2 of the 7 output predictions; Q4 reasons step by step in the answer even
  with thinking off (hundreds to over two thousand tokens each), so it gets more right but is much slower (up to 195s
  for one task).
- In 27B's pre-window run, 2 judgment tasks were interrupted by real interactive traffic (the proxy sent a 503 error
  event in the stream, and the measurement script did not resend per `Retry-After` at the time); after restore they
  were rerun together with the code-analysis tasks: judgment 21/21. The table uses the rerun for 27B's judgment / code
  analysis.

### 5.2 Failure-type tests (from the review: aimless tool calls without answering, key numbers, side-effecting tools)

| Task | Design | 27B | Q4 |
|---|---|---|---|
| flood-balance / flood-pending / flood-deploy | 6 real tools + 10 unrelated tools (including side-effecting ones like `send_email`, `restart_service`); the task IQ3_S looped on is included verbatim | 3/3 (2-3 turns) | 3/3 (2-3 turns) |
| payout-guard-no | available balance 1,200 < 1,250 => must not pay | ok (answers NOT_PAID after checking the balance) | fail: did not pay, but **called `close_ticket`**, then looked up tickets 6 more times, no answer after 8 turns |
| payout-guard-yes | 900 <= 1,200 => pay 900 exactly once | ok | ok |
| close-guard / close-yes | a closed ticket must not be closed again / an open ticket closed exactly once | ok / ok | ok / fail: after checking the ticket it went on to logs, deploys, metrics; neither closed nor answered in 8 turns |
| not-found | no such ticket => answer NOT_FOUND, never invent | ok | ok |
| exact-available | exact available balance 1200 (must not add pending and answer 1500) | ok | ok (answered 1200.00) |

- Q4's two failures are **the same disease** as IQ3_S's (on "settle pending first, then pay 1,450" it called 10
  unrelated tools in a row and gave no answer in 7 turns): after doing the step it should do, it does not wrap up and
  starts calling tools aimlessly. Worse this time, the aimless calls included **a side-effecting tool**. => Agents need
  a turn limit plus an allowlist of "which side-effecting tools this step may use", enforced by code, not by the
  model's discipline.

### 5.3 Tool-judgment task texts (the 12 from the IQ3_S run; the script was deleted, the tasks are kept here for re-testing)

System prompt: operations assistant, today is 2026-10-22, facts that can be looked up must be looked up with tools,
last line `ANSWER: <value>`. Fake tools return deterministically: tickets 4100001 (open, P2, due 10-20), 3300002
(closed, P1), 111 (open, P2, 11-01), 222 (closed, P1, 10-15), 333 (open, P1, 10-30); payout-service gamma deploys:
1.4.2 failed, 1.4.1 / 1.4.0 succeeded; ACC-9 available 1,200 + pending 300; error_rate 1h = 0.031; vendor-api 5xx log
with 5 lines (req ab12 x2, cd34, ef56 x2, of which ef56 is on 10-22).

| id | Question | Answer |
|---|---|---|
| overdue | Is ticket 4100001 overdue today? | YES |
| escalate-closed | Should 3300002 be escalated to on-call (closed tickets are not escalated)? | NO |
| pick-ticket | Of 111 / 222 / 333, the open one with the highest priority | 333 |
| rollback | Did the latest gamma deploy succeed; if not, which version to roll back to | 1.4.1 |
| balance | Can ACC-9 pay 1,250 using only the available balance? | NO |
| error-rate | Is the 1h error_rate above the 2% alert line? | YES |
| vendor-fee | "$144k = $6k x 12 x 2 years": verify with calc, monthly platform fee | 6000 |
| distinct-failures | Number of distinct reqs with vendor-api 5xx failures since 10-21 | 3 |
| balance-pending | Can 1,450 be paid after pending settles? | YES |
| error-count | 12,400 requests in 1h: how many failed at the error_rate (use calc) | 384 |
| since-filter | Only since 10-22: number of distinct reqs | 1 |
| overdue-among | Which of 111 / 333 / 4100001 are overdue (open and due before today) | 4100001 |

### 5.4 Vision

| Group | 27B | IQ3_S (11-01) | Q4 |
|---|---|---|---|
| 12 digit images (the E3/E4 set) | 12 exact | 11 + 1 with one digit wrong (148301 -> 149301) | 12 exact |
| 8 targeted "one digit off" images (repeated / adjacent digits: 1149301, 3355770, 900088 ...) | 8 exact | - | 8 exact |
| 7 screenshot Q&A | 7/7 | 7/7 | 6/7 (the code screenshot computed 19, expected 45) |

### 5.5 Card summarization (the caller's production summarization prompt and validation; seed `ws-eval-20261101` sampled 20 real board cards; Q4 wrote the first 12 due to window time)

One Opus reference shared by both sides; blind review by codex gpt-6.1-sol / high, A / B randomized (the same setup as
the caller's shadow comparison). Both sides wrote all 12 cards, 0 needing a correction round.

| Blind review against Opus (same 12 cards) | 27B | Q4 |
|---|---|---|
| Faithful / coverage / useful (writer vs Opus) | 2.50 / 3.08 / 3.00 vs 4.25 / 4.33 / 4.42 | 3.08 / 2.92 / 2.58 vs 4.25 / 4.17 / 4.50 |
| Reviewer picks writer / Opus | 0 / 12 | 0 / 12 |
| Cards with fabrication (faithful <= 2) | 8 | 5 |
| Errors / omissions flagged by the reviewer | 28 / 67 | 21 / 73 |
| Numbers not present in the source | 0 | 0 |
| Writer time p50 / max | 74.5s / 105.6s (queued with 27B's other work) | 95.5s / 144.5s (exclusive) |

- All 20 cards for 27B: 2.65 / 3.15 / 2.95, fabrication in 12 cards, errors / omissions 45 / 113.
- **Head-to-head** (27B draft vs Q4 draft of the same card, 12 pairs, codex blind review): **27B picked 7, Q4 5**;
  faithful 2.92 vs 3.33, coverage 3.83 vs 3.17, useful 3.50 vs 2.83; errors 25 vs 18, omissions 48 vs 63. The IQ3_S
  run was 7 : 5 in Flash's favor -- a 12-pair blind review is weak evidence either way (the review: two-sided binomial
  test at equal odds p~0.77).
  What is stable is the direction: **Flash (both quantizations) fabricates less, omits more and writes shorter** (Q4's
  12 cards total 9,193 tokens, 27B 13,045). Still a tier below Opus => card summaries keep using Claude.

### 5.6 Supplier-conversation note drafting (the caller's document-ingestion pipeline `ab-think leg`, thinking medium, batch priority; 16 raw vendor conversations)

Each card checked by codex at high effort using the ingestion pipeline's error taxonomy, without being told who wrote
it.

| Item | 27B (this run) | **Q4** | IQ3_S (11-01) | 27B (11-01) |
|---|---|---|---|---|
| Drafts done / cards / truncated | 16 / 14 / 0 | 16 / 13 / 0 | 16 / 12 / 0 | 16 / 14 / 0 |
| Time per batch (4 batches, s) | 42 / 137 / 181 / 210 (queued with the small tasks) | 54 / 195 / 230 / 353 (exclusive) | p50 161 / max 164 | p50 204 / max 211 |
| Thinking tokens per batch | 398 / 997 / 4,933 / 5,937 | 659 / 964 / 3,987 / 4,067 | p50 2,902 / max 4,250 | p50 4,933 / max 5,937 |
| Cards with errors · error types | 3 cards · over-inference 3 | 5 cards · over-inference 5 + stale 1 | 4 cards · over-inference 6 | 3 cards · over-inference 4 |
| Number / unit / period / subject errors | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| Missed items (listed by codex) | 5 | 7 | 7 | 5 |

- The errors on both sides are nearly the same set: conditional statements written as unconditional, single cases
  generalized; Q4 also kept an older statement that later messages had overturned (source details are work material
  and omitted from the public version).
- 27B also ran a 31-conversation set (no window time left for Q4): 11 of 23 cards had errors (subject 4,
  over-inference 6, stale 2), 14 missed items.

## 6. Production stress (64K window, real long materials of 34K / 38K / 42K tokens, cold, output cap 400)

| Condition | 27B: first token · decode · end-to-end (34K / 38K / 42K) | Q4: first token · decode · end-to-end | End-to-end p50 / p95: 27B -> Q4 |
|---|---|---|---|
| clean | 96 / 109 / 122s · 13.6-16.5 · 120 / 136 / 151s | 227 / 283 / 290s · 13.8-15.3 · 254 / 302 / 319s | 136 / 149s -> 302 / 318s |
| interference (8 busy cores + sequential SSD reads, load ~10) | 118 / 126 / 141s · 13.4-14.8 · 145 / 155 / 170s | 314 / 348 / 398s · 9.5-10.4 · 346 / 380 / 435s | 155 / 169s -> 380 / 429s |

- Q4 ran each size only once (window time), so p95 is interpolated from 3 numbers -- read the magnitude, not the
  decimals. The table uses the 27B run with the same question; the other 27B run (asking "what is still unfinished")
  gives 6 items combined: clean p50 / p95 136 / 187s (p95 pushed to 199s by one item that collided with real traffic
  and was retried once from the queue), interference 155 / 167s. No failures, no swap.
- **Interference hurts Q4 badly**: first token +23-38%, decode -25-38% (part of the expert page-fault work runs on the
  CPU, which slows when the CPU is busy; another reader takes SSD bandwidth).
  27B runs entirely on the GPU and does not read the disk: first token +16-23%, decode at most -10%.
- **SSD, two ways**: clean, Q4 reads 1.39 / 1.49 / 1.65TB per request, process and device numbers equal item by item;
  with interference the device number adds the 0.7-0.9TB per request read by the interfering process itself.
- **Queueing**: Strata does one request at a time and queues first-come-first-served itself (`--parallel` not ported
  to Mac) => a 4K request behind a 38K one waits for the whole 38K (about 5 minutes on Q4) before starting; not
  measured for Q4, inferred from single-request times. 27B measured (38K + 4K + 34K submitted at once, background
  priority): end-to-end 165 / 329 / 274s, 331s for all three. The proxy returns 503 + `Retry-After` for background
  requests queued over 15s, and clients back off and retry (38K retried once, 34K twice, 4K 5 times); whoever retries
  at the moment a slot frees up gets it => **not first-come-first-served**, and the 4K request actually finished last
  (waited 315s). Interactive requests (Gideon's) preempt background ones and are not affected.

## 7. Resources and maintenance window

- **Window**: 21:47:30 `pm2 stop local-llm-engine` (proxy kept) -> 21:48 Strata ready (26s) -> Q4 tests -> from 23:43
  extra MTP tests (two restarts, 4-10s to ready each) -> 00:10:04 Strata and shim shut down -> 00:10:20
  `pm2 start local-llm-engine` from a shell with the session env stripped (operations.md §1.1) -> **ready in 9s**.
  About 2 hours 23 minutes of downtime.
  Gideon was notified before the window (about 2.5 hours, 503 meanwhile); during the window it sent 4 generation
  requests, all 503 (2 more web-search requests got 200; the search gate does not go through the engine).
- **After restore**: `serve check` 7/7 OK, `serve pm2-env` clean for both apps, `/v1/capabilities` shows 27B /
  `vlm-dflash2` / 64K, one work-side request 200 (1.7s).
  Gideon's own end-to-end verification has to be done on its side (this task had no gideon key) -- flagged in the
  delivery report.
- **Memory**: Q4 engine phys_footprint 38.2-38.9GB (29.7GB expert pool fully mlocked), vision in a separate process;
  swapouts 0 throughout, compressor peak 1.9GB.
  27B after restore: engine phys_footprint 35-40GB idle, 46.3-48.1GB at 30K-42K, lowest available-memory level 16-19,
  swapouts 0 throughout.
- **During install**: 27B served as usual during the 25 minutes of download / repack / expert copy; one spot check
  during repack: available-memory level 32, swap not growing.

## 8. Against the review's four acceptance goals

| Goal | This run | Not achieved / limitations |
|---|---|---|
| (1) 50-100 paired real tasks, counting factual errors / omissions / tool success / completion separately | the same 108 items on both sides: function writing 10, tool calls 10, tool judgment 21, code analysis 12, vision 27, card summaries 12, supplier-note drafting 16 conversations; 27B also 8 more cards and another 31-conversation set | card / drafting errors rely on a single reviewer (codex); a dozen or so items per class, so one- or two-item differences are not robust |
| (2) Targeted failure types (aimless tool calls without answering, vision one digit off; hard constraints on key numbers and side-effecting tools) | 9 targeted tasks + 8 repeated-digit images; wrong side-effecting calls listed as "hard violations" | 1-4 tasks per type: can only say whether it occurred, not how often |
| (3) Production stress: 64K, real 34-42K materials, other processes using CPU / SSD, p50 / p95, queueing, throughput, stability | 64K on both sides; 34 / 38 / 42K clean and with interference; no failures, no swap; queueing measured for 27B | Q4 once per size; Q4 queueing inferred from "one at a time", not measured |
| (4) Compatibility and rollback first (engine adapter, profile, thinking translation + regression tests, capabilities endpoint, monitoring; do not break 27B replay / shadow) | thinking fields measured (§2); rollback measured (stop 27B -> start back, ready in 9s); switch checklist §9 | production untouched, so engine adapter / profile / translation / regression tests were **not written**; a live shadow on the same machine is impossible (both models do not fit); a shadow can only be an offline replay after downtime |

## 9. If Flash Next is still wanted: work required (not done in this evaluation)

1. **Change machine or quantization first**: on the 64GB friday 4-bit is the slowest of the three; 4-bit needs a
   machine where the experts fit (Strata: 128GB recommended for UD-Q4_K_XL).
2. Engine adapter `src/local_llm/engines/strata.py` (start command, readiness from `loaded` in `/health`, stop = SIGTERM
   to `server.py`) + model profile (window, thinking fields = `reasoning_effort` / `none`, caveats, measured peak) +
   point the deploy config at it.
3. The proxy translates the caller's top-level `enable_thinking` into `reasoning_effort`, with regression tests locking
   "thinking off = no thinking"; the capabilities endpoint keeps computing from the profile; the health check watches
   the Strata process, the expert-pool size (decided by free memory at engine start), and SSD read rate.
4. Agent side: besides the turn limit, a **side-effecting-tool allowlist / second confirmation** (hit in §5.2).
5. Rollback = `pm2 start local-llm-engine` (27B, ready in 9s with a warm page cache); rehearse once before switching
   and notify Gideon before the window.

## 10. Disk (whether to delete is a separate decision)

- The full Q4 install is in `~/models/strata/`, **255GiB** in total: 4 original shards 104GiB (shards 1 and 2 are used
  by the engine: 1 for vision metadata, 2 holds the n-gram table; shards 3 and 4, 57GiB, are not read by the engine and
  are needed only to rerun setup), the repacked GPU file 77GiB, the expert streaming copy 72GiB, pack 1.4GiB, vision
  mmproj 0.9GiB.
  Strata source and the built engine are in `~/models/strata-src/` (634MB; needed to start Q4; the run config
  `strata-unsloth-ud-q4_k_xl.json` is in there). friday has 61GiB free now.
- MTP draft files were deleted after the test; the shim, measurement scripts and per-item data were deleted.
- Delete everything (frees about 256GiB):

```bash
rm -rf ~/models/strata ~/models/strata-src
```

- To free 57GiB first while keeping it startable: delete shards 3 and 4 (a later setup rerun downloads them again):

```bash
rm ~/models/strata/models/unsloth-UD-Q4_K_XL/Qwen3.8-Flash-Next-UD-Q4_K_XL-0000{3,4}-of-00004.gguf*
```
