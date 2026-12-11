# Qwen3-Embedding-0.6B -- measured facts, decision history, how to measure

> **Profile (single source of truth) = `src/local_llm/models/qwen3_embedding_0_6b.py`**: repo and pinned revision, local
> dir, native dimension, whether dims can be truncated (MRL), query instruction, measured worker peak. The runner-up
> `bge-m3` keeps a profile too (`src/local_llm/models/bge_m3.py`), only so the A/B can be reproduced.
> Protocol constants such as truncation length / batch size / inputs per call live in the `EMBED_*` section of
> `src/local_llm/serve/config.py`. This page only records how things were measured and when they were decided; the
> code is authoritative for numbers.
> How the service uses it: [../design/embedding.md](../design/embedding.md).

## 1. What this model is

- `Qwen/Qwen3-Embedding-0.6B`, 1024 dims, **MRL** (the first N dims can be taken directly and re-normalized),
  **instruction-aware**: queries get `Instruct: <task>\nQuery:` prepended, documents do not (the official
  recommendation is an English instruction); last-token pooling. Runs fp16 / MPS in the worker
  (`serve/embedworker.py::Encoder`).
- The current query instruction (`QUERY_PROMPT`) says "find relevant passages from past engineering work sessions" --
  it was written for a dev harness's session retrieval, so it is applied only for callers that the deploy config allows
  to use `query`.

## 2. Decision history

| Date | Decision |
|---|---|
| 2026-10-21 | Use a dedicated small embedding model, not the generation model; load on demand, not resident; survey before deciding |
| 2026-10-21 | The A/B picks Qwen3-Embedding-0.6B (§3): clearly better recall; the slower encoding is paid only once, during the initial full backfill |
| 2026-10-21 | Store all 1024 dims (truncating to 512 loses 0.07 hit@10; callers that need to save storage use half precision instead of truncating) |
| 2026-10-21 | Truncation length 1024 tokens (`config.EMBED_MAX_TOKENS`): 2048 does not improve recall and encodes 1.5x slower (§3.2) |

## 3. A/B (2026-10-21 on friday, M5 Pro; the caller's session-vector A/B harness, seed `sv-ab-1`)

- 98 real retrieval questions: **find sessions by ticket**, 38 (query = ticket title, relevant = sessions attached to
  that ticket) + **find past troubleshooting by error**, 60 (query = the symptom description at the time, relevant =
  the session that recorded the conclusion). Corpus: 92 relevant sessions + 2230 random distractor sessions, 8746
  real (redacted) passages in total; relevance is per **session** (passages ranked by score -> deduplicated by session).
- "De-verbatim" view: passages whose body literally contains the first 24 characters of the query are removed before
  scoring (keyword search finds those anyway; the comparison is about who finds matches when the wording differs).
- Both models with the same truncation (first 1024 tokens per passage), fp16, MPS; one fresh process per model (so peak
  memory is clean). All encoding goes through `embedworker.Encoder` (never write a separate encoder for an A/B, or the
  numbers will not be comparable).

### 3.1 Recall

| Model@dims | View | All hit@10 · recall@10 · MRR@10 | By ticket hit@10 · MRR@10 | By error hit@10 · MRR@10 |
|---|---|---|---|---|
| **qwen3-embedding-0.6b@1024** | as is | **0.878** · 0.840 · **0.649** | 0.974 · 0.822 | **0.817** · 0.539 |
| **qwen3-embedding-0.6b@1024** | de-verbatim | **0.775** · 0.736 · **0.514** | 0.711 · 0.475 | **0.817** · 0.539 |
| qwen3-embedding-0.6b@512 (MRL truncation) | de-verbatim | 0.704 · 0.663 · 0.496 | 0.658 · 0.470 | 0.733 · 0.513 |
| qwen3-embedding-0.6b@256 | de-verbatim | 0.684 · 0.637 · 0.462 | 0.684 · 0.471 | 0.683 · 0.457 |
| bge-m3@1024 (dense) | as is | 0.622 · 0.578 · 0.466 | 0.868 · 0.701 | 0.467 · 0.317 |
| bge-m3@1024 (dense) | de-verbatim | 0.500 · 0.448 · 0.347 | 0.553 · 0.396 | 0.467 · 0.317 |

| Model | Encoding passages/s · tokens/s | Passages truncated at 1024 | Load | Single query p50 / p95 | Peak RSS · MPS |
|---|---|---|---|---|---|
| qwen3-embedding-0.6b | 12.1 · 8,331 | 3825 / 8746 | 3.4s | 20 / 22 ms | 2,937 MB · 3,216 MB |
| bge-m3 | **33.9** · 24,098 | 4596 / 8746 | 3.3s | 12 / 120 ms | 3,897 MB · 2,160 MB |

Rationale: (1) recall -- in the de-verbatim view Qwen hit@10 0.775 vs 0.500, MRR 0.514 vs 0.347, with the biggest gap
on "by error" (0.817 vs 0.467); it also leads across the board in the as-is view.
(2) speed -- bge-m3 encodes 2.8x faster, but that only affects the initial backfill (35K distinct bodies at the time:
about 48 GPU minutes for Qwen vs 17 for bge-m3); afterwards daily additions are small and queries take tens of
milliseconds either way.
(3) bge-m3's sparse vectors were not tested: lexical matching is done by the caller's keyword search; the semantic leg
is needed for the "different wording" half.

### 3.2 Truncation length

| Qwen truncation | De-verbatim hit@10 · recall@10 · MRR@10 | By ticket hit@10 | By error hit@10 | Encoding passages/s | Passages truncated |
|---|---|---|---|---|---|
| 1024 tokens | 0.775 · 0.736 · 0.514 | 0.711 | 0.817 | 12.1 | 3825 / 8746 |
| 2048 tokens | 0.775 · 0.736 · 0.513 | 0.737 | 0.800 | 8.3 (note: the second half shared the GPU with another test) | 81 / 8746 |

bge-m3 at 2048 tokens is slightly worse (de-verbatim hit@10 0.459, MRR 0.343) => truncation length is not why it lost.

### 3.3 Memory (`phys_footprint`, after a full request = `EMBED_MAX_INPUTS` inputs x 1024 tokens)

| How it was started | Peak |
|---|---|
| Qwen, standalone `Encoder` | 3,759 MB |
| Qwen, worker started through the proxy (`phys_footprint_peak`) | **4,215 MB** (the profile's `peak_gb` uses this) |
| bge-m3, standalone `Encoder` | 3,867 MB (never measured through the worker) |

Do not use RSS (`ru_maxrss`) as the peak: MPS memory is not fully counted in RSS (the same worker: RSS 2.7GB,
footprint 4.2GB).

### 3.4 Live, through the proxy (2026-10-21)

Cold start, first query 3.9s; warm queries 58-88 ms; a batch of 32 passages x 1024 tokens 6.3s (with other work on the
GPU); about 3s / 32 passages when idle. Yielding and idle-exit measurements:
[../design/embedding.md](../design/embedding.md) §5. Cosine distance does not separate "relevant / irrelevant" (best
relevant passage distance p50 0.35 / p90 0.47, top-10 irrelevant passages p50 0.40) => ranking relies on rank order;
never use a distance threshold as a relevance criterion.

## 4. How to measure (follow this before changing the profile)

- **Peak**: on the host, send one full request through the proxy (`EMBED_MAX_INPUTS` inputs, each longer than
  `EMBED_MAX_TOKENS` tokens), then read the worker process's `phys_footprint_peak`
  (`footprint -p <pid> --noCategories -f bytes`; the worker pid is `embed.last_seen.pid` in the proxy's `/healthz`).
  Record it as the profile's `peak_gb` (never estimate). It directly decides whether the proxy allows loading
  (`config.embed_need_mb`).
- **Recall A/B**: the A/B driver (question set, corpus, scoring) is the caller's business and lives in the caller's
  repo; encoding must go through `serve/embedworker.py::Encoder`, one fresh process per model. A new candidate first
  gets a model profile (pinned revision), then runs the same question set in both views.
- **Install / download**: see [../design/embedding.md](../design/embedding.md) §6; only the revision pinned in the
  profile is accepted.
