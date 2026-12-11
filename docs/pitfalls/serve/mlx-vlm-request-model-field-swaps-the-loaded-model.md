# mlx-vlm: the request's `model` field swaps out the loaded model; prefix cache is off by default and goes to disk when on; no window = the model's native length

Also in: models

## Symptom (2026-10-21 on friday, mlx-vlm 0.7.9)
- Sending `"model": "qwen"` (with the model preloaded at startup via `--model <local dir>`) -> 400 `Failed to load model: Cannot find an appropriate cached snapshot folder …`.
  Source `mlx_vlm/server/app.py::get_cached_model`: if the requested model differs from the cached one it **unloads the resident model, then loads the requested one**
  => any caller can make the server unload its model (and a local path means a second large model in memory).
- `GET /health` shows `apc_enabled: false`: the prefix cache is off by default, so every turn of a multi-turn chat does a full prefill (14K tokens ≈ 35 s);
  once enabled, `APC_DISK_ENABLED` defaults to 1 = data derived from callers' prompts (KV blocks) is written to disk.
- Without `--max-kv-size` the effective context is the model's native length (262K for Qwen3.8), not the deployment window you assumed.

## Rule
- The proxy rewrites `model` in every request body to the served model path (`pin_model` in `serve/proxy.py`; `deploycfg.Deploy.served_model`); the usage log keeps the caller's original value.
- `/admin/*` (swap / unload model) and `/metrics` are never forwarded (`serve/config.py::classify_path`).
- How the engine starts is fixed in the adapter: `src/local_llm/engines/mlx_vlm.py::argv` - `--max-kv-size` = profile window, env `APC_ENABLED=1` + `APC_DISK_ENABLED=0`;
  profile field `models.Apc.disk_enabled` is always False.

## Locks
- Lock: tests/test_proxy.py::test_caller_cannot_choose_the_model
- Lock: tests/test_proxy.py::test_admin_and_metrics_are_never_forwarded_even_with_a_valid_key
- Lock: tests/test_engines.py::test_vlm_dflash2_argv_and_env_exactly
- Lock: tests/test_models.py::test_apc_never_goes_to_disk_by_default
- Mutation: `proxy-lets-the-caller-choose-the-model`

## Source
- agent-dev-harness knowledge card `mlx-vlm-request-model-field-swaps-the-loaded-model` (verified 2026-10-21)
- agent-dev-harness `docs/design/qwen-serve.md` §5 (the prefix cache must not leak content across callers and never goes to disk)
