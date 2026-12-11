# -*- coding: utf-8 -*-
"""Small shared test helpers (⛔ not fixture magic: explicit import, explicit calls)."""
from __future__ import annotations

import copy
import json
import os
import socket
from typing import Any, Dict, Optional

from local_llm.serve import deploycfg as D

#: A deploy config "like friday, but entirely on loopback + temp dirs". Tests that change it use `deploy_dict(**changes)`.
BASE: Dict[str, Any] = {
    "machine": "testhost",
    "repo_dir": "~/local_llm",
    "lan_addr": "127.0.0.1",
    "proxy_port": 18080,
    "engine_port": 18081,
    "embed_port": 18082,
    "allowed_peers": {"loopback": "127.0.0.1"},
    "model": "qwen3.8-27b-8bit",
    "engine_profile": "vlm-dflash2",
    "embed_model": "qwen3-embedding-0.6b",
    "key_dir": "~/keys",
    "usage_dir": "~/usage",
    "venv": "~/venvs/llm",
    "embed_venv": "~/venvs/embed",
    "pm2": {"engine_app": "t-engine", "proxy_app": "t-proxy"},
    "callers": {
        "work": {"default_priority": "background", "max_pending": 8,
                 "embed": {"input_types": ["query", "document"], "default": "", "max_pending": 8}},
        "gideon": {"default_priority": "interactive", "max_pending": 4,
                   "embed": {"input_types": ["document"], "default": "document", "max_pending": 4}, "handoff": True},
        "isolation-probe": {"default_priority": "interactive", "max_pending": 2, "probe": True},
        "probe-bg": {"default_priority": "background", "max_pending": 4, "probe": True},
    },
}


#: Same, but with Inkling-2-Mini resident (Strata engine): no venv, has a strata block.
STRATA_OVER: Dict[str, Any] = {"model": "inkling-2-mini-sq20", "engine_profile": "strata-metal",
                               "strata": {"root": "~/strata", "data_dir": "~/models-ext/strata", "update_cron": "20 4 * * *"}}


def strata_deploy_dict(**over) -> Dict[str, Any]:
    d = deploy_dict(**STRATA_OVER)
    del d["venv"]
    d.update(copy.deepcopy(over))
    return d


#: Same, but with Qwen4-35B-A3B-oQ8e resident (oMLX engine): has venv and an omlx block, optionally keeps the strata block (standby background auto-update).
OMLX_OVER: Dict[str, Any] = {
    "model": "qwen4-35b-a3b-oq8e",
    "engine_profile": "omlx-metal",
    "venv": "~/venvs/omlx",
    "omlx": {"model_dir": "~/models-ext/omlx/models", "base_path": "~/models-ext/omlx/base",
             "cache_dir": "~/models-ext/omlx/cache", "cache_max_size": "512GB"},
}


def omlx_deploy_dict(*, with_strata: bool = False, **over) -> Dict[str, Any]:
    d = deploy_dict(**OMLX_OVER)
    if with_strata:
        d["strata"] = copy.deepcopy(STRATA_OVER["strata"])
    d.update(copy.deepcopy(over))
    return d


#: Extra seconds the fake engine oversleeps **on every** sleep in the "timer coalescing" variant (hand-measured, ⛔ not derived from code under test). Source: in sessions
#: dispatched on friday, `time.sleep(0.25)` overslept about 85ms on average, up to about 150ms (2026-10-22); a 2026-10-25 re-measurement in a dispatched session
#: gave `sleep(0.05)` -> 0.11-0.19s, `sleep(0.25)` -> 0.29-0.40s. Usage and rationale: pitfall card
#: docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md.
TIMER_SLACK_S = 0.15


def deploy_dict(**over) -> Dict[str, Any]:
    d = copy.deepcopy(BASE)
    d.update(copy.deepcopy(over))
    return d


def make_deploy(home: str, **over) -> D.Deploy:
    """A deploy config under a temp HOME (key dir / usage log both inside `home`)."""
    d = deploy_dict(**over)
    path = os.path.join(str(home), "serve.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False)
    return D.load(path, home=str(home))


def free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()
