# -*- coding: utf-8 -*-
"""oMLX (`omlx serve --headless`) adapter (Apple Silicon Metal / M5 NAX + PLE SSD offload + built-in Lightning MTP +
xgrammar).

Why configuration goes through a file + env (`model_settings.json` + `OMLX_API_KEY` / `OMLX_HEADLESS`):
- the engine's per-model switches (`qwen4_ple_ssd_offload`, `a8_prefill_enabled`, `mtp_enabled`, `trust_remote_code`,
  `enable_thinking`, `max_context_window`, `is_pinned`) are read only from `<base_path>/model_settings.json`; there are
  no CLI flags for them;
- `serve engine` writes this JSON atomically via `files()` before starting, and the health check `serve check` compares
  the on-disk copy via `files_drift`, so anti-regression switches like `a8_prefill_enabled: false` always match the
  declaration (oMLX only reads `model_settings.json` at startup and never rewrites it; measured 2026-12-05);
- the engine key goes via env `OMLX_API_KEY` (not on the `ps` command line); model and cache dirs all live in the deploy
  config's `omlx` block (external Thunderbolt 5 drive `/Volumes/Models/omlx`), `HF_HOME` also points into
  `<base_path>/hf-cache` plus `--no-hf-cache` + `HF_HUB_OFFLINE=1`, so nothing is written to the host's internal disk.
"""
from __future__ import annotations

import json
import os
from typing import Dict, List, Mapping, Tuple

#: Schema version of `model_settings.json` (oMLX 0.8.5 `omlx/model_settings.py`).
SETTINGS_VERSION = 3
#: After startup oMLX calls `setproctitle("omlx-server")` (omlx/process_title.py), rewriting the `ps` command line;
#: the health check cannot read CLI args back from `ps`, so it checks the process name + the 7 non-sensitive CLI args
#: oMLX saves to `<base_path>/settings.json` at startup.
PS_TITLE = "omlx-server"


def need_dir(dirs: Mapping[str, str], key: str) -> str:
    v = str(dirs.get(key) or "").strip()
    if not v:
        raise ValueError("the oMLX engine needs omlx.%s in the deploy config (no default)" % key)
    return v


def _need_build(model):
    b = model.omlx
    if b is None:
        raise ValueError("model %s is not installed by oMLX (no omlx declaration in its profile)" % model.id)
    return b


def model_settings_path(dirs: Mapping[str, str]) -> str:
    return os.path.join(need_dir(dirs, "base_path"), "model_settings.json")


def model_settings(model, profile) -> Dict[str, object]:
    """Content written to `<base_path>/model_settings.json` (pure).
    - `enable_thinking: False` is the default-off fallback; for thinking requests the proxy sends `enable_thinking: true`
      + the effort explicitly via `ThinkingWire`;
    - `a8_prefill_enabled` / `qwen4_ple_ssd_offload` / `mtp_enabled` / `trust_remote_code` all come from the model
      profile's `OmlxBuild`."""
    b = _need_build(model)
    return {
        "version": SETTINGS_VERSION,
        "models": {
            b.model_id: {
                "a8_prefill_enabled": bool(b.a8_prefill),
                "enable_thinking": False,
                "is_pinned": True,
                "max_context_window": int(model.context_window),
                "mtp_enabled": bool(b.mtp and profile.speculative),
                "qwen4_ple_ssd_offload": bool(b.ple_ssd_offload),
                "trust_remote_code": bool(b.trust_remote_code),
            },
        },
    }


def files(model, profile, *, host: str, port: int, slots: int, dirs: Mapping[str, str]) -> Dict[str, str]:
    """Files to write before starting (`{path: body}`; written atomically by `serve engine`, compared by the health check
    via `files_drift`)."""
    del host, port, slots
    cfg = model_settings(model, profile)
    return {model_settings_path(dirs): json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n"}


def required_paths(model, profile, dirs: Mapping[str, str]) -> List[str]:
    """Files that must exist before starting (`serve engine` exits rc 3 if any is missing, and runs `blocked_paths` on each
    non-directory path to catch external-drive TCC blocks)."""
    del profile
    b = _need_build(model)
    mdir = os.path.join(need_dir(dirs, "model_dir"), b.model_id)
    return [
        os.path.join(mdir, "config.json"),
        os.path.join(mdir, "model.safetensors.index.json"),
    ]


def argv(model, profile, *, home: str, venv_bin: str, host: str, port: int, engine_key: str, slots: int,
         dirs: Mapping[str, str]) -> Tuple[List[str], Dict[str, str]]:
    del home, profile
    b = _need_build(model)
    model_dir = need_dir(dirs, "model_dir")
    base_path = need_dir(dirs, "base_path")
    cache_dir = need_dir(dirs, "cache_dir")
    cache_max_size = need_dir(dirs, "cache_max_size")
    out = [
        os.path.join(venv_bin, "omlx"), "serve",
        "--model-dir", model_dir,
        "--base-path", base_path,
        "--host", host,
        "--port", str(port),
        "--max-concurrent-requests", str(int(slots)),
        "--paged-ssd-cache-dir", cache_dir,
        "--paged-ssd-cache-max-size", cache_max_size,
        "--memory-guard", b.memory_guard,
        "--no-hf-cache",
        "--headless",
    ]
    env = {
        "OMLX_API_KEY": engine_key,
        "OMLX_HEADLESS": "1",
        "HF_HUB_OFFLINE": "1",
        "HF_HOME": os.path.join(base_path, "hf-cache"),
    }
    return out, env


def settings_want(model, profile) -> Dict[str, object]:
    """oMLX has no `GET /v1/settings`; per-model settings are checked by comparing `<base_path>/model_settings.json`
    (`files`)."""
    del model, profile
    return {}


def is_ready(health: dict) -> bool:
    """`GET /health` -> ready or not (oMLX returns 503 `status=loading` while preloading the resident model, then 200
    `status=healthy`)."""
    return health.get("status") == "healthy"


def settings_json_path(dirs: Mapping[str, str]) -> str:
    return os.path.join(need_dir(dirs, "base_path"), "settings.json")


def live_settings_want(model, profile, *, host: str, port: int, slots: int, dirs: Mapping[str, str]) -> Dict[str, object]:
    """oMLX saves its CLI args to `<base_path>/settings.json` at startup: the health check compares these 8 non-sensitive
    fields instead of the `ps argv` that `setproctitle` overwrites."""
    del profile
    b = _need_build(model)
    return {
        "host": host,
        "port": int(port),
        "model_dir": need_dir(dirs, "model_dir"),
        "memory_guard_tier": b.memory_guard,
        "max_concurrent_requests": int(slots),
        "ssd_cache_dir": need_dir(dirs, "cache_dir"),
        "ssd_cache_max_size": need_dir(dirs, "cache_max_size"),
        "hf_cache_enabled": False,
    }


def extract_live_settings(raw):
    """Extract the non-sensitive CLI args from the raw `<base_path>/settings.json` (never reads the `auth` block).
    Missing file / bad JSON -> None."""
    if not raw:
        return None
    try:
        j = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(j, Mapping):
        return None
    srv = j.get("server") or {}
    mod = j.get("model") or {}
    mem = j.get("memory") or {}
    sch = j.get("scheduler") or {}
    cac = j.get("cache") or {}
    hf = j.get("huggingface") or {}
    if not all(isinstance(x, Mapping) for x in (srv, mod, mem, sch, cac, hf)):
        return None
    return {
        "host": srv.get("host"),
        "port": srv.get("port"),
        "model_dir": mod.get("model_dir"),
        "memory_guard_tier": mem.get("memory_guard_tier"),
        "max_concurrent_requests": sch.get("max_concurrent_requests"),
        "ssd_cache_dir": cac.get("ssd_cache_dir"),
        "ssd_cache_max_size": cac.get("ssd_cache_max_size"),
        "hf_cache_enabled": hf.get("hf_cache_enabled"),
    }
