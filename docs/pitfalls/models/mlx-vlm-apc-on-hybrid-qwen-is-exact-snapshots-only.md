# mlx-vlm's prefix cache (APC) on hybrid-attention Qwen is whole snapshots only; its knobs are env-only and invisible in `ps`

Also in: serve

## Symptom (2026-10-22 on friday, replaying real sessions + `/v1/cache/stats`)
- As soon as two callers' > 2K-token requests alternate, their snapshots evict each other and every turn recomputes from scratch (1–4 s → 30–45 s).
- Tuning `APC_NUM_BLOCKS` does nothing: the block pool is never used (`pool_used` always 0, `stores` always 0, `resident_bytes == exact_resident_bytes`).
- Raising only the snapshot count without the memory cap doesn't help either: snapshots get evicted by the byte cap. `evictions` doesn't count replaced snapshots — look at `exact_hits` / `exact_stores`.
- A default was changed mid-experiment, after which every run silently carried the new parameter ("change one variable at a time" was broken); only the `/v1/settings` recorded per run could reconcile the real settings.

## Root cause
Hybrid attention (most layers are linear attention) can only restore state from a **checkpoint** ⇒ hits depend entirely on whole snapshots (full-attention KV + linear-layer state; about 1 GB per 15K-token session).
The two real knobs are "how many to keep" and "how much memory they may use", and mlx-vlm reads them only from env (no command-line equivalent).

## Rule
- Snapshot count / memory cap are model-profile facts: `src/local_llm/models/qwen3_8_27b_8bit.py::APC` (per-setting measurements in that comment).
- The engine starts with env (`engines/mlx_vlm.py::argv`); the health check compares the same declaration `engines.settings_want` against the running engine's `GET /v1/settings` (`serve/health.py::settings_drift`)
  — ⛔ don't trust what the launcher thinks it passed; the effective settings always come from `/v1/settings`.
- Switching the thinking level also invalidates the cache (pitfall `switching-thinking-level-mid-session-drops-the-cache.md`).

## Locks
- Lock: tests/test_engines.py::test_engine_env_and_the_settings_check_carry_the_same_declaration
- Lock: tests/test_health.py::test_settings_drift_compares_by_value_and_names_each_mismatch
- Lock: tests/test_health.py::test_judge_reports_engine_settings_left_from_the_old_declaration_as_pending
- Lock: tests/test_engines.py::test_vlm_dflash2_argv_and_env_exactly
- Lock: tests/test_models.py::test_qwen27b_facts_by_hand

## Source
- agent-dev-harness knowledge card `mlx-vlm-apc-on-hybrid-qwen-is-exact-snapshots-only` (verified 2026-10-22 E3.1)
- agent-dev-harness knowledge card `shared-engine-experiments-probe-at-background-priority`, item 3 (experiment launchers must not derive parameters from the live config)
- agent-dev-harness `docs/design/qwen-agent-eval.md` §5.3 / §10.1
