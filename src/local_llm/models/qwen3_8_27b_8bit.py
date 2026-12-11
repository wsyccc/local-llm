# -*- coding: utf-8 -*-
"""Model profile for Qwen3.8-27B-8bit (mlx-community). Every number was **measured** on friday (M5 Pro 64GB); raw data
lives in the NAS archive `artifacts/work/qwen-agent-eval/`, conclusions in `docs/models/qwen3.8-27b-8bit.md`.
Re-measure before changing any number here.

- Vision variant (`Qwen3_5ForConditionalGeneration`; mlx-community has no text-only 27B build); the vision variant was
  chosen deliberately (2026-10-21).
- Hybrid attention (48 of 64 layers are linear attention): the prefix cache can only store whole snapshots, see `APC`.
"""
from __future__ import annotations

from local_llm.models import Apc, ChatModel, Drafter, EngineProfile, Thinking

# ── Thinking (measured 2026-10-25 against 10.0.0.9:18080, plus experiment E0) ─────────────────────────────
#: - Switch = request **top-level** `enable_thinking`: mlx-vlm 0.7.9 reads only this
#:   (`server/request_normalization._build_gen_args`).
#: - `chat_template_kwargs: {"enable_thinking": true}` is **ignored** by the engine (no thinking; prompt tokens are
#:   byte-identical to thinking-off).
#: - Effort = top-level `reasoning_effort`; **giving only the effort turns thinking on** (reasoning output appears);
#:   neither field given = no thinking.
#: - The template accepts only low / medium / xhigh; high / minimal -> engine 500 (template raise_exception).
THINKING = Thinking(switch_field="enable_thinking", effort_field="reasoning_effort",
                    efforts=("low", "medium", "xhigh"), effort_implies_on=True, default_on=False,
                    ignored_fields=("chat_template_kwargs",))

#: DFlash 2 draft model (incoai/Qwen3.8-27B-DFlash2, revision pinned).
DRAFTER = Drafter(repo="incoai/Qwen3.8-27B-DFlash2", revision="015e795645c74b1a" "0eeef3b570031fb6" "2e769bc5",
                  rel="models/Qwen3.8-27B-DFlash2", kind="dflash")

# ── Prefix cache (APC) checkpoints (experiment E3.1; mlx-vlm reads these only from env, no CLI flags) ──────
#: For this hybrid-attention model APC **stores only whole snapshots** (KV of the 16 full-attention layers + linear-layer
#: state, ~1GB per snapshot for a 15K-token session); the block pool is never used (`/v1/cache/stats` pool_used is
#: always 0) => hits are decided by "how many snapshots are kept" and "how much memory snapshots may use".
#: Engine default is 2 snapshots + an automatic cap (working set / 10, ~5GB on friday): as soon as two callers alternate
#: requests > 2048 tokens, each evicts the other's snapshot and every turn is fully recomputed (1-3s -> 30-45s).
#: Measured per setting (recompute seconds per turn from turn 3 of a work session):
#:   default 2 / auto cap: alternating with 3.9K and 13K Gideon-style requests, or two long sessions -- all miss, 35-46s;
#:   4 / auto cap: 3.9K alternation hits (1.2-4s); 13K alternation and two long sessions still miss;
#:   6 / 8GB: same as above;
#:   **8 / 12GB: everything hits (1.2-4s); time to first token of the 13K Gideon-style request drops 31.7s -> 2.2s**.
#: Cost: APC resident memory up to ~8GB. Rollback: set back to 2 / engine default -> restart the engine.
APC = Apc(checkpoint_entries=8, memory_max_gb=12.0, disk_enabled=False)

#: Tokens per prefill chunk for the vlm profiles (`--prefill-step-size`; mlx-vlm default 2048). When an interactive
#: request preempts a background one, the preempted request stops only after finishing its current chunk => the chunk
#: length is directly the extra wait for the interactive request (2026-10-22 `fairness-probe` 120s, foreground short
#: request p95: 2048 -> 4.87s, 1024 -> 2.81s, 512 -> 1.71s); long-input prefill speed at 512 vs 2048 is within the
#: jitter of 5 reruns of the same config (361-415 tok/s).
PREFILL_STEP_SIZE = 512

#: Deploy window: raised 32768 -> 65536 (2026-10-22) because agent clients start compacting early inside 32K and an
#: OpenCode turn reading whole files in parallel hits 400 at 32K.
#: Measured: 42,712-token input prefill 139.2s (307 tok/s), decode 13.0 tok/s, engine peak 49.48GB. The cost was
#: accepted; do not claw it back with KV quantization.
CONTEXT_WINDOW = 65536

PROFILES = {
    "dspark-dflash2": EngineProfile(
        "dspark-dflash2", "mlx_dspark", "dflash", True, False, peak_gb=39.6, peak_ctx=32768,
        why="mlx-dspark + DFlash 2. No vision: image parts are dropped in tools._flatten_content and qwen3_5 loads "
            "text-only through mlx-lm (the vision tower is sanitized away) -- measured 2026-10-21, answer NO_IMAGE"),
    "dspark-baseline": EngineProfile(
        "dspark-baseline", "mlx_dspark", "baseline", False, False, peak_gb=37.4, peak_ctx=32768,
        why="mlx-dspark without speculative decoding (A/B baseline profile)"),
    # The vlm profile's peak_gb was measured with APC 8 / 12GB + prefill chunk 512. vlm (measured at a 32K window) was
    # never measured at 64K => peak_problem rules it unusable.
    "vlm": EngineProfile(
        "vlm", "mlx_vlm", "", False, True, peak_gb=47.1, peak_ctx=32768,
        why="mlx-vlm server: vision, no speculative decoding (9.4 / 9.7 tok/s; no reason to keep it resident)"),
    # vlm-dflash2 (the resident profile): measured 49.48GB at a 64K window (the peak reached by the 42,712-token long
    # input; APC resident was 0GB in that run).
    # Not separately measured: "snapshots full + one 64K request" at the same moment -- to measure it, follow
    # "How to measure" in docs/models/qwen3.8-27b-8bit.md.
    "vlm-dflash2": EngineProfile(
        "vlm-dflash2", "mlx_vlm", "", True, True, peak_gb=49.5, peak_ctx=65536,
        why="mlx-vlm + DFlash 2 draft model (mlx-vlm 0.7.9 --draft-kind dflash): vision + speculative decoding "
            "(16.7 / 17.7 tok/s)"),
}

MODEL = ChatModel(
    id="qwen3.8-27b-8bit",
    repo="mlx-community/Qwen3.8-27B-8bit",
    rel="models/Qwen3.8-27B-8bit",
    native_context=262144,
    context_window=CONTEXT_WINDOW,
    thinking=THINKING,
    drafter=DRAFTER,
    apc=APC,
    prefill_step_size=PREFILL_STEP_SIZE,
    profiles=PROFILES,
    caveats=(
        "Vision reads runs of repeated digits one digit short (327388 -> 32788); numbers / amounts in screenshots "
        "must be re-checked by code or another model",
        "Counting / extracting numbers is unreliable (61 actual occurrences answered as 48 / 50): get facts from code, "
        "let the model only phrase them",
        "Identical requests without a seed give identical output: change the seed when retrying",
    ),
)
