# -*- coding: utf-8 -*-
"""local_llm.agent.pi.config -- this round's Pi config (`models.json` / `settings.json` under `PI_CODING_AGENT_DIR`; pure functions + writing to disk).

- provider = the local relay (`relay.Relay`): `baseUrl` = relay URL, `apiKey: "$<token env name>"` (a one-time token; the real key never enters any Pi file);
- `compat.thinkingFormat: "qwen"` (the thinking field is written at the top level; used when the server capability `thinking.switch_field` is `enable_thinking`);
- context window from the server capability `context_window`; the thinking-level map only contains levels the server accepts (`thinking.efforts`), Pi's other levels map to None;
- `settings.json`: 10 retries / backoff (6 were not enough under cross load), compaction threshold = window - output cap - margin, telemetry / update checks off.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Sequence

PROVIDER = "local"
#: Pi's thinking level names (its own set; ones the server does not accept map to None = off).
PI_THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
#: Output cap for one answer (the engine server default is 2048, not enough with thinking on).
MAX_TOKENS = 8192


def thinking_level_map(efforts: Sequence[str]) -> Dict[str, Any]:
    """Pi level -> level sent to the server (pure): accepted ones unchanged, others None."""
    return {lvl: (lvl if lvl in efforts else None) for lvl in PI_THINKING_LEVELS}


def config_files(*, relay_base_url: str, token_env: str, caps, model_id: str = "", max_tokens: int = MAX_TOKENS,
                 vision: bool = True) -> Dict[str, Dict[str, Any]]:
    """-> `{file name: JSON}` (pure). `caps` = `local_llm.client.capabilities.Caps`. Compaction threshold = window - output cap - margin."""
    reserve = max(8192, max_tokens + 8192)
    inputs = ["text", "image"] if (vision and caps.vision) else ["text"]
    return {
        "models.json": {"providers": {PROVIDER: {
            "name": "local-llm", "baseUrl": relay_base_url, "apiKey": "$" + token_env,
            "api": "openai-completions", "authHeader": True,
            "compat": {"thinkingFormat": "qwen", "supportsReasoningEffort": True, "supportsDeveloperRole": False,
                       "supportsStore": False, "maxTokensField": "max_tokens", "supportsUsageInStreaming": True},
            "models": [{"id": model_id or caps.model_id, "name": caps.model_id, "reasoning": bool(caps.thinking_efforts),
                        "thinkingLevelMap": thinking_level_map(caps.thinking_efforts),
                        "input": inputs, "contextWindow": int(caps.context_window), "maxTokens": int(max_tokens),
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}]}}},
        "settings.json": {
            "retry": {"enabled": True, "maxRetries": 10, "baseDelayMs": 3000, "maxAgentDelayMs": 120000,
                      "provider": {"timeoutMs": 900000, "maxRetries": 0}},
            "httpIdleTimeoutMs": 900000,
            "compaction": {"enabled": True, "reserveTokens": reserve, "keepRecentTokens": 8000},
            "enableInstallTelemetry": False, "enableAnalytics": False, "quietStartup": True,
            "images": {"autoResize": True}},
    }


def write_config(agent_dir: str, **kw) -> Dict[str, str]:
    os.makedirs(agent_dir, exist_ok=True)
    out = {}
    for name, obj in config_files(**kw).items():
        p = os.path.join(agent_dir, name)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1)
        out[name] = p
    return out
