# -*- coding: utf-8 -*-
"""mlx-dspark (`mlx-dspark serve`) adapter. No vision (measured + read the source: `tools._flatten_content` drops image
parts and qwen3_5 uses the text-only loader); speculative decoding via `--mode dflash`.

- `--no-thinking`: no thinking by default (callers can turn it on per request).
- `--context-window` = the model profile's deploy window.
- The key goes via the `--api-key` flag (the only option mlx-dspark accepts; the health check masks the value when
  comparing argv).
- No `GET /v1/settings` => `settings_want` is always {} (nothing to compare).
"""
from __future__ import annotations

import os
from typing import Dict, List, Tuple


def argv(model, profile, *, home: str, venv_bin: str, host: str, port: int, engine_key: str,
         slots: int) -> Tuple[List[str], Dict[str, str]]:
    del slots  # mlx-dspark has no concurrency flag; the proxy still lets only `slots` requests through
    out = [os.path.join(venv_bin, "mlx-dspark"), "serve", "--model", os.path.join(home, model.rel),
           "--mode", profile.mode, "--host", host, "--port", str(port), "--api-key", engine_key,
           "--context-window", str(model.context_window), "--no-thinking"]
    if profile.speculative:
        if model.drafter is None:
            raise ValueError("profile %s needs speculative decoding, but model %s has no draft model" % (profile.name, model.id))
        out += ["--drafter", os.path.join(home, model.drafter.rel)]
    return out, {"HF_HUB_OFFLINE": "1"}


def settings_want(model, profile) -> Dict[str, object]:
    del model, profile
    return {}


def is_ready(health: dict) -> bool:
    """`GET /health` response -> ready or not (mlx-dspark: status=ok)."""
    return health.get("status") == "ok"
