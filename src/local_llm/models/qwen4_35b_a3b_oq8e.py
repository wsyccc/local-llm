# -*- coding: utf-8 -*-
"""Model profile for Qwen4-35B-A3B-oQ8e-mtp (mlx-community, oMLX 0.8.5 + M5 NAX Metal). Every number was **measured** on
friday (M5 Pro 64GB); process, comparisons and troubleshooting history are in `docs/models/qwen4-35b-a3b-oq8e.md`.
Re-measure before changing any number here.

- MoE with 35B total / 3B active parameters per token + a 20.48B PLE N-gram table (23.04GB) + vision tower (0.89GB) +
  built-in MTP head (0.91GB); 62.05GB in total.
- Engine = oMLX 0.8.5 (`omlx serve --headless`, precompiled M5 NAX Metal kernels + strict `json_schema` via `xgrammar`);
  `qwen4_ple_ssd_offload=True` keeps the 21.46 GiB PLE table on SSD and reads rows on demand, bringing resident weights
  down to 36.33 GiB (measured peak 43.0GB at a 64K window, 0 swap).
- `a8_prefill_enabled=False` is mandatory: a controlled experiment on 2026-12-05 showed that enabling `a8_prefill` causes
  an endless repetitive high-effort thinking loop at temperature 0 (the 550087 case hit the 12,000-token cap); with it
  off, 4/4 runs converge and 42K prefill shows almost no slowdown (19.5s / 2,192 tok/s).
"""
from __future__ import annotations

from local_llm.models import ChatModel, EngineProfile, OmlxBuild, Thinking, ThinkingWire

# ── Thinking (measured 2026-12-05 directly against oMLX 0.8.5 :18091, see docs/models/qwen4-35b-a3b-oq8e.md §2) ──────
#: The caller-side contract is **unchanged** (same fields as Inkling / 27B): switch = top-level `enable_thinking`,
#: effort = top-level `reasoning_effort`; giving only the effort turns it on; neither given = off.
#: oMLX side (`model_settings.json` sets `enable_thinking: false` as the default-off fallback):
#: - sending only `reasoning_effort` without `enable_thinking: true` stays off, locked by the default
#:   `enable_thinking: false`;
#: - the native Qwen4 template levels are `off / low / high / xhigh`, and oMLX maps `medium` to `high` => the proxy,
#:   via `ThinkingWire`, always writes `enable_thinking: true/false` explicitly, translates `medium` to `high`, and
#:   removes `reasoning_effort` when thinking is off.
THINKING = Thinking(switch_field="enable_thinking", effort_field="reasoning_effort",
                    efforts=("low", "medium", "high", "xhigh"), effort_implies_on=True, default_on=False,
                    ignored_fields=("chat_template_kwargs",))
WIRE = ThinkingWire(effort_field="reasoning_effort", off="",
                    efforts={"low": "low", "medium": "high", "high": "high", "xhigh": "xhigh"},
                    on_default="high", drop=(),
                    drop_template_kwargs=("enable_thinking", "reasoning_effort", "thinking_mode"),
                    switch_field="enable_thinking")

#: oMLX 0.8.5 production-locked settings (validated by experiment A on 2026-12-05; pitfall card
#: docs/pitfalls/models/omlx-a8-prefill-causes-qwen4-long-thinking-loop.md).
BUILD = OmlxBuild(model_id="Qwen4-35B-A3B-oQ8e-mtp", ple_ssd_offload=True, a8_prefill=False, mtp=True,
                  trust_remote_code=True, memory_guard="balanced")

#: Deploy window: Gideon needs 64K (same as in the Inkling period).
CONTEXT_WINDOW = 65536

# Peak (measured 2026-12-05 on friday at a 64K window, full 95-question suite + 42.7K long input): `phys_footprint`
# 38.0GB idle, 43.0GB peak (system wired peak 44.34GB, Swapouts=0). Experiment A with `a8_prefill` off peaked at 42.0GB;
# the profile conservatively uses the full-suite peak of 43.0GB.
PROFILES = {
    "omlx-metal": EngineProfile(
        "omlx-metal", "omlx", "", True, True, peak_gb=43.0, peak_ctx=CONTEXT_WINDOW,
        why="oMLX 0.8.5 (M5 NAX Metal + PLE SSD offload + built-in Lightning MTP, a8_prefill off to prevent long "
            "repetitive thinking); 64K peak 43.0GB, 0 swap, short decode 59 tok/s, 42K first token 19.5s / "
            "decode 65.7 tok/s"),
}

MODEL = ChatModel(
    id="qwen4-35b-a3b-oq8e",
    repo="mlx-community/Qwen4-35B-A3B-oQ8e-mtp",
    rel=BUILD.model_id,
    native_context=262144,
    context_window=CONTEXT_WINDOW,
    thinking=THINKING,
    drafter=None,
    apc=None,
    prefill_step_size=None,
    profiles=PROFILES,
    caveats=(
        "On synthetic all-digit images vision occasionally reads one extra digit in a run (330820 -> 3308820, "
        "570022 -> 5700022, 900088 -> 9000088; 13/16 exact): numbers / amounts in screenshots must be re-checked "
        "by code or another model",
        "Predicting output from code screenshots is unreliable (screenshot QA: 7 questions, code-output wrong): "
        "use the code sandbox for exact results",
        "Computed numbers are not rounded on their own (12,400 x 3.1% answered as 384.4): ask for an integer "
        "explicitly in the prompt, or compute it in code",
        "Native Qwen4 thinking levels are only low / high / xhigh; when a caller sends medium the proxy translates "
        "it to high (measured output is identical)",
    ),
    wire=WIRE,
    omlx=BUILD,
)
