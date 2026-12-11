# When an oMLX model defaults to thinking off, sending only `reasoning_effort` does not turn thinking on: the proxy must add `enable_thinking` explicitly via `ThinkingWire`

Also in: serve

## Symptom
- 2026-12-05, direct to oMLX 0.8.5 (`model_settings.json` sets `enable_thinking: false` as the fallback, so thinking is off by default), running the 11-item `proto` matrix:
  - `reasoning_effort: low / medium / high / xhigh` alone (without `enable_thinking: true`) → all returned `reasoning_chars=0, ctok=3` (thinking still off).
  - `enable_thinking: true` + `reasoning_effort: medium` together → thinking on as expected (`rchars=13` / 503 characters on the `zh` reasoning item).
  - The native Qwen4 template only knows `off / low / high / xhigh`; oMLX internally maps `medium` to `high` (the two produce token-identical output).

## Root cause
`omlx/model_settings.py` merges the model-level `enable_thinking: false` into the template variables; when the request body doesn't explicitly pass `enable_thinking: true`,
`reasoning_effort` alone doesn't flip `enable_thinking` to True. Yet the `local_llm` caller contract specifies `effort_implies_on=True`.

## Rule
- `ThinkingWire` gains an optional `switch_field` (oMLX sets `"enable_thinking"`); before forwarding, the proxy translates uniformly via `models.engine_body`:
  - thinking off (`enable_thinking=False`, or neither given) → write `enable_thinking: False` and remove `reasoning_effort` and the thinking keys of `chat_template_kwargs`;
  - thinking on (only `reasoning_effort`, or `enable_thinking=True`) → write `enable_thinking: True` and the mapped `reasoning_effort` (`medium → high`; only the switch given → `high`).
- The caller contract (`thinking` in `/v1/capabilities`) stays unchanged; ⛔ callers must not branch by engine.

## Locks
- Lock: tests/test_models.py::test_engine_body_translates_omlx_thinking_fields
- Lock: tests/test_engines.py::test_omlx_model_settings_and_argv
- Mutation: `omlx-wire-missing-switch`

## Source
- 2026-12-05 Qwen4-35B-A3B oMLX protocol measurements: `docs/models/qwen4-35b-a3b-oq8e.md` §2.1
