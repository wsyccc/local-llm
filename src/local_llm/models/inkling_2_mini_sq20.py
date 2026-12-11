# -*- coding: utf-8 -*-
"""Model profile for Inkling-2-Mini SQ-20 (Thinking Machines Lab; the SQv2-20 file packaged by Strata). Every number was
**measured** on friday (M5 Pro 64GB); process and decision history are in `docs/models/inkling-2-mini-sq20.md`.
Re-measure before changing any number here.

- Looped MoE: 26.4B total parameters, 3.4B active per token (48 virtual passes over 24 layers); text + images; SQ-20 =
  19.37GB, fully resident in unified memory on a 64GB Mac (unlike Qwen3.8-Flash-Next, which streams experts from SSD).
- Engine = Strata's `strata-inkling` (Metal), fronted by Strata's own Python server (`serve/server.py`); this repo's
  adapter is `engines/strata_inkling.py`.
"""
from __future__ import annotations

from local_llm.models import ChatModel, EngineProfile, StrataBuild, Thinking, ThinkingWire

# ── Thinking (2026-11-29: read Strata 0.2.23 source + measured directly against :18090, see
#    docs/models/inkling-2-mini-sq20.md §2) ───────────────────────────────────────────────────────────────────
#: The caller-side contract is **unchanged** (same fields as 27B): switch = top-level `enable_thinking`, effort =
#: top-level `reasoning_effort`; giving only the effort turns it on; neither given = off.
#: Strata is different (`ThinkingWire`, translated by the proxy before forwarding):
#: - top-level `enable_thinking` is **not read** (`serve/frontend.py::_chat_inputs` reads only `reasoning_effort` /
#:   `reasoning.effort` / `chat_template_kwargs`);
#: - no effort in the request -> server default `low` (`serve/inkling_dialect.py::DEFAULT_EFFORT`) => without
#:   translation every "thinking off" request would think;
#: - off = `reasoning_effort: "none"` (the template writes `Thinking effort level: 0`).
THINKING = Thinking(switch_field="enable_thinking", effort_field="reasoning_effort",
                    efforts=("minimal", "low", "medium", "high", "xhigh"), effort_implies_on=True, default_on=False,
                    ignored_fields=("chat_template_kwargs",))
WIRE = ThinkingWire(effort_field="reasoning_effort", off="none",
                    efforts={"minimal": "minimal", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"},
                    on_default="medium", drop=("enable_thinking",),
                    drop_template_kwargs=("enable_thinking", "reasoning_effort", "thinking_mode"))

#: Strata 0.2.23 SQ-20 v2 (16 KiB-aligned layout; `strata_control/inkling_family.py::SQ20_FILE` and its pinned sha256).
BUILD = StrataBuild(family="inkling-2-mini", size="SQ-20", arch="inkling2_loop", exe="component:strata-inkling", shape="inkling2",
                    model="models/inkling-2-mini/Inkling-2-Mini-SQv2-20.strata",
                    vision="models/inkling-2-mini/Inkling-2-Mini-Vision-v2.strata",
                    tokenizer="packs/inkling-2-mini-sq-20/tokenizer",
                    drafter="models/inkling-2-mini/dflash2.safetensors",
                    sha256="429671f8eb5b50e5" "93856e6eb82ebb7d" "a9d1f07e99b55343" "8b196f72cc86a6d6")

#: Deploy window: Gideon needs 64K (friday usage logs over the last 3 days: p50 20K, max 47.6K tokens; 2026-11-29).
CONTEXT_WINDOW = 65536

# Peak is measured differently from the mlx profiles (2026-11-29 on friday at a 64K window,
# docs/models/inkling-2-mini-sq20.md §3.2): Strata mmaps the model file and hands it to the GPU as wired memory, which
# is **not** counted in the process phys_footprint (the engine process footprint is only 4.3-4.9GB) => peak = system
# wired delta + the non-wired part of the engine process tree footprint. 22.6GB idle; a 50,215-token long input pushes
# it to 25.0GB. The DFlash 2 draft shows no measurable speedup on M5 Pro (median decode 37.1 -> 37.3 tok/s) => not
# attached.
PROFILES = {
    "strata-metal": EngineProfile(
        "strata-metal", "strata_inkling", "", False, True, peak_gb=25.0, peak_ctx=CONTEXT_WINDOW,
        why="Strata strata-inkling (Metal), fully resident, no draft model; vision on the GPU (Vision v2). Short-output "
            "decode 37 tok/s, 50K input first token 61s"),
}

MODEL = ChatModel(
    id="inkling-2-mini-sq20",
    repo="thinkingmachines/Inkling-2-Mini (Strata package: strata-engine/Inkling-2-Mini-Strata)",
    rel=BUILD.model,
    native_context=1048576,
    context_window=CONTEXT_WINDOW,
    thinking=THINKING,
    drafter=None,
    apc=None,
    prefill_step_size=None,
    profiles=PROFILES,
    caveats=(
        "Vision reads runs of repeated digits one digit short (227711 -> 22771) and occasionally repeats a digit "
        "string (330820 -> 3308202033082020): numbers / amounts in screenshots must be re-checked by code or "
        "another model",
        "Predicting output from code screenshots is unreliable (screenshot QA: 1 of 7 wrong): use the code sandbox "
        "for exact results",
        "Computed numbers are not rounded on their own (12,400 x 3.1% answered as 384.4): ask for an integer "
        "explicitly in the prompt, or compute it in code",
        "The same material tokenizes 17-29% longer than with Qwen (English / code / Chinese; 42.7K -> 50.2K), about "
        "23% shorter for hash-dense text: callers that sized budgets from engine-reported token counts must "
        "re-estimate for this model (the client's estimate still errs high)",
    ),
    wire=WIRE,
    strata=BUILD,
)
