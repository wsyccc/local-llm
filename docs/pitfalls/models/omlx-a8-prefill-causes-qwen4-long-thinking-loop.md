# oMLX's `a8_prefill_enabled` triggers a repetition loop in Qwen4-35B-A3B-oQ8e's long thinking at temperature 0: production must force it off

Also in: serve

## Symptom
- 2026-12-05 on friday (M5 Pro 64 GB, oMLX 0.8.5, `Qwen4-35B-A3B-oQ8e-mtp`, PLE SSD offload + Lightning MTP), measured on
  a long forum-thread summarization task (thread 550087, `temperature=0`, `reasoning_effort=high`, `max_tokens=12000`):
  - With `a8_prefill_enabled=True` the model fell into a repetition loop inside `<think>`; MTP log `copy=9809/9866`, hit the full `12,000 tokens` (93.9 s),
    `finish_reason=length`, empty `content`.
  - Changing only `a8_prefill_enabled=False` (keeping `mtp_enabled=True`, cache cleared, controlled rerun): `temp=0` `medium`/`high` and
    `temp=0.6, top_p=0.95` `medium`/`high` **4/4 converged cleanly in 60–68 s (3,575–3,897 tok) with `finish_reason=stop` and valid JSON output**.
  - 42K cold prefill barely slowed down (19.49 s / 2,192 tok/s vs 18.0–20.4 s / 2,093–2,375 tok/s with it on); decode at 65.66 tok/s was slightly faster.

## Root cause
oMLX's INT8-activation prefill (`qwen35_oq_a8` / `m5_gather_qmm_a8`) introduces slight numerical drift on long inputs for 8-bit-quantized Qwen4, which greedy decoding at temperature 0
amplifies into repeated-sentence loops in long thinking chains; on M5 Pro, turning it off costs almost nothing in 42K prefill throughput.

## Rule
- The model profile `src/local_llm/models/qwen4_35b_a3b_oq8e.py::BUILD.a8_prefill` is forced to `False`.
- `src/local_llm/engines/omlx.py::model_settings` writes `a8_prefill_enabled: False` into `<base_path>/model_settings.json`,
  atomically before `serve engine` starts; `serve check` keeps comparing the on-disk file via `files_drift` to catch drift.
- ⛔ After upgrading oMLX don't casually turn `a8_prefill_enabled` back on unless a rerun of the `550087` `temp=0 + high` measurement proves no repetition.

## Locks
- Lock: tests/test_models.py::test_qwen4_oq8e_facts_by_hand
- Lock: tests/test_engines.py::test_omlx_model_settings_and_argv
- Mutation: `omlx-a8-prefill-on`

## Source
- 2026-12-05 Qwen4-35B-A3B 8-bit evaluation and controlled-variable investigation: `docs/models/qwen4-35b-a3b-oq8e.md` §4
