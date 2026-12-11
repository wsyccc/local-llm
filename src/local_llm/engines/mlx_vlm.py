# -*- coding: utf-8 -*-
"""mlx-vlm (Blaizzy/mlx-vlm 0.7.9, `mlx_vlm.server`) adapter. Supports vision; attaches the DFlash 2 draft model for
speculative decoding.

Why it is started this way (measured on friday 2026-10-21 / 10-22; pitfalls in `docs/pitfalls/`):
- No thinking by default (only `--enable-thinking` turns it on); thinking is enabled per request via top-level fields
  (model profile `thinking`).
- The key goes via env `MLX_VLM_SERVER_API_KEY` (not visible in ps).
- `--max-kv-size` = the model profile's deploy window (without it the model's native 262K is used).
- The prefix cache (APC) is **off** by default; enabled with env `APC_ENABLED=1` plus `APC_DISK_ENABLED=0` -- by default
  it **writes KV blocks to disk**, which is data derived from caller prompts and must never touch disk. Snapshot count /
  memory cap can only be given via env (no CLI flags).
- `--max-num-seqs` = number of slots the proxy lets through: unset = unlimited => two requests arriving at the same
  moment are merged into **the same prefill batch**, and the short one is left-padded to the long one's length
  (measured: a 17-token Gideon request sat through a 13K prefill, 57s).
- `--prefill-step-size` = the model profile's chunk length (preemption waits for the current chunk to finish).
- `HF_HUB_OFFLINE=1`: the server never downloads anything (all paths are local directories).
"""
from __future__ import annotations

import os
from typing import Dict, List, Tuple


def argv(model, profile, *, home: str, venv_bin: str, host: str, port: int, engine_key: str,
         slots: int) -> Tuple[List[str], Dict[str, str]]:
    out = [os.path.join(venv_bin, "mlx_vlm.server"), "--model", os.path.join(home, model.rel),
           "--host", host, "--port", str(port), "--max-kv-size", str(model.context_window),
           "--max-num-seqs", str(int(slots)), "--prefill-step-size", str(model.prefill_step_size)]
    if profile.speculative:
        if model.drafter is None:
            raise ValueError("profile %s needs speculative decoding, but model %s has no draft model" % (profile.name, model.id))
        out += ["--draft-model", os.path.join(home, model.drafter.rel), "--draft-kind", model.drafter.kind]
    env: Dict[str, str] = {"HF_HUB_OFFLINE": "1", "MLX_VLM_SERVER_API_KEY": engine_key}
    want = settings_want(model, profile)
    if want:
        env["APC_ENABLED"] = "1"
        env["APC_DISK_ENABLED"] = "0"
        env["APC_CHECKPOINT_ENTRIES"] = str(want["apc_checkpoint_entries"])
        env["APC_MEMORY_MAX_GB"] = str(want["apc_memory_max_gb"])
    return out, env


def settings_want(model, profile) -> Dict[str, object]:
    """Settings passed via env that are invisible on the command line (`current` of `GET /v1/settings`). No APC
    parameters in the model -> {} (APC off, nothing to compare)."""
    if model.apc is None:
        return {}
    return {"apc_enabled": True, "apc_disk_enabled": bool(model.apc.disk_enabled),
            "apc_checkpoint_entries": int(model.apc.checkpoint_entries),
            "apc_memory_max_gb": float(model.apc.memory_max_gb)}


def is_ready(health: dict) -> bool:
    """`GET /health` response -> ready or not (mlx-vlm: status=healthy and loaded_model non-empty)."""
    return health.get("status") == "healthy" and bool(health.get("loaded_model"))
