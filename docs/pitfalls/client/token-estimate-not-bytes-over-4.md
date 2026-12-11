# Estimating Qwen tokens without a tokenizer: "bytes / 4" undercounts by more than half

## Symptom
The line `2026-10-21T12:55:29Z [pod-watcher] p1 tick ok sha=3acbd37e` x 10 = 580 bytes; the real Qwen3.8 tokenizer gives 370 tokens, bytes / 4 estimates only 145.
In logs / JSON / git log, 1 byte ≈ 0.44-0.73 tokens; material sized with /4 overflows the window as soon as it is sent (or a caller packs up to /4 and the engine returns 400).

## Root cause
Qwen's tokenizer **splits numbers digit by digit**; logs, JSON, hashes and timestamps are dense in digits and punctuation. One Chinese character is about 0.5 tokens;
English prose is about 4.5 characters per token.

## Rule
- Always estimate tokens with `src/local_llm/client/context.py::estimate_tokens`: 1 per CJK character, 1 per digit, 1 per punctuation mark, 1 per `LETTERS_PER_TOKEN`
  consecutive letters, 1 per newline - **err on the high side**. Do not switch to bytes / 4, and do not "optimize" to a cheaper coefficient without recalibrating.
- Images are counted separately: `context.image_tokens` (same formula as Qwen-VL preprocessing; one Retina screenshot is several thousand tokens).
- Recalibration: on the host, measure real material with the model's own tokenizer (`transformers.AutoTokenizer.from_pretrained(<model dir>)`); if the coefficients
  change, update the table below and the ground-truth values in the locks.

## Calibration table (2026-10-21, friday, real Qwen3.8 tokenizer; estimate / real all >= 1)
| Material | Characters | Real tokens | Estimate / real |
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

The tightest is hash / date-dense material. Live: one 994x1464 screenshot + caption was estimated at 1,588; the engine reported 1,541.

## Locks
- Lock: tests/test_context.py::test_estimate_never_undercounts_real_tokens - expected values are measured with the real tokenizer
- Lock: tests/test_context.py::test_estimate_counts_by_character_class
- Mutation: `estimate-bytes-over-4`

## Source
- agent-dev-harness knowledge card `qwen-token-estimate-digits-split-bytes-over-4-undercounts` (verified 2026-10-21)
- agent-dev-harness `docs/design/localllm.md` §4.1 (calibration table)
