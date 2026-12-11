# Strata ignores top-level `enable_thinking` and thinks at low when no level is given: when the resident model moves to Strata, the proxy must translate the thinking fields

Also in: serve

## Symptom
- 2026-11-01 (Strata 0.1.55, Qwen3.8-Flash-Next), measured directly: only top-level `enable_thinking: false` (how our client turns thinking off) → it thinks anyway;
  nothing given → thinks at the template's default level; only `reasoning_effort: none` / `chat_template_kwargs.enable_thinking: false` turn it off.
- 2026-11-29 (Strata 0.2.23, Inkling-2-Mini), source reading + direct check on `:18090`: likewise ignores top-level `enable_thinking`; no level in the request → server default level **low**
  (not the template's 0.9) ⇒ forwarded as is, **every "thinking off" request was thinking** (slow, output budget eaten by thinking).

## Root cause
Strata's OpenAI-style entry point (the request-reading part of `serve/frontend.py`) only recognizes `reasoning_effort` / `reasoning.effort` / `chat_template_kwargs`;
with no level given it uses `serve/inkling_dialect.py::DEFAULT_EFFORT` (`low`, overridable by `reasoning_effort` in the run config). Our caller contract is the mlx-vlm one
(top-level switch + level; neither given = off).

## Rule
- The caller contract **does not change** (`/v1/capabilities` still serves `thinking`); the engine-side encoding is recorded as `wire` (`models.ThinkingWire`) in the model profile `models/<model>.py`,
  and the proxy rewrites by it before forwarding: `src/local_llm/models/__init__.py::engine_body` (only on `serve/config.py::THINKING_WIRE_PATHS`).
- The run config sets `reasoning_effort: "none"` (`engines/strata_inkling.py::run_config`): paths the proxy doesn't translate (Anthropic-style, Responses) don't think when no level is given.
- After a Strata version change, the first contract check is "thinking off really doesn't think" (`think_off` in `serve/strataupdate.py::smoke_verdict`): if the thinking-field encoding changed → roll back.
- ⛔ Don't make each caller change its encoding (Gideon / the dev harness / the Pi relay all send top-level fields per the capability table); translation happens only in the proxy.

## Locks
- Lock: tests/test_models.py::test_engine_body_translates_the_callers_thinking_fields
- Lock: tests/test_proxy.py::test_proxy_translates_thinking_for_an_engine_that_reads_another_field
- Lock: tests/test_engines.py::test_strata_run_config_exactly
- Lock: tests/test_strataupdate.py::test_smoke_verdicts
- Mutation: `proxy-skips-thinking-wire`, `wire-default-is-on`, `run-config-default-effort-missing`

## Source
- 2026-11-01 Flash-Next trial `docs/models/qwen3.8-flash-next-trial.md` §2, 4-bit follow-up `docs/models/qwen3.8-flash-next-q4-trial.md` §2
- 2026-11-29 switch to Inkling: `docs/models/inkling-2-mini-sq20.md` §2
