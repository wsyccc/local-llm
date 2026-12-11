# Qwen reading images drops one digit from runs of repeated digits; counting / extracting numbers is unreliable — re-check key numbers in code

Also in: serve

## Symptom (2026-10-21 on friday, `serve bench` vision probe + real work)
- Every vision mistake was the same kind: `327388` → `32788`, `537660` → `53760`, with or without speculative decoding ⇒ the model's own reading.
- Both profiles miscounted the number of startups in a log (actual 61, answered 48 / 50).

## Root cause
A limit of the model's capability, not introduced by the engine / speculative decoding.

## Rule
- These are caveats in the model profile (`src/local_llm/models/qwen3_8_27b_8bit.py::MODEL.caveats`), passed to callers verbatim via `/v1/capabilities`
  (`serve/capabilities.py::build` → `client/capabilities.py::Caps.caveats`); callers use them to let code fetch the facts and the model only phrase them.
- The vision probe requires digits to match **exactly** to judge "can see"; one or two digits off counts as partial (`serve/probe.py::vision_verdict`).

## Locks
- Lock: tests/test_probe.py::test_vision_verdict_needs_the_exact_digits
- Lock: tests/test_pitfalls_serve.py::test_model_caveats_reach_callers_through_capabilities
- Mutation: `capabilities-drop-caveats`

## Source
- agent-dev-harness `docs/design/qwen-serve.md` §3 (measurements)
