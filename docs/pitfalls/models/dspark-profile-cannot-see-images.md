# The mlx-dspark profile can't see images: images are silently dropped and the model answers NO_IMAGE

Also in: client

## Symptom (2026-10-21 on friday)
The same vision-capable Qwen3.8, started under the mlx-dspark profile: the vision probe prompt had only 39 tokens left (the image never made it in) and the answer was `NO_IMAGE`; no error.

## Root cause
`mlx_dspark/tools.py::_flatten_content` simply drops the non-text parts of a message; `load.py::_route_target` routes qwen3_5 to mlx-lm's text-only loader (the vision tower is sanitized away).
⇒ "Can it see images" is a fact about the **engine profile**, not just the model.

## Rule
- Each engine profile's `vision` is a measured value (`src/local_llm/models/qwen3_8_27b_8bit.py::PROFILES`); the server capability `model.vision` comes from the **resident profile**, not the model.
- Client sends an image while the server says it can't see → `vision_unsupported`, no request sent (the pre-check in `client/core.py::Client._call`).
- For accuracy with images, key numbers are re-checked by code (pitfall `qwen-reads-repeated-digits-one-short.md`).

## Locks
- Lock: tests/test_capabilities_serve.py::test_vision_and_speculation_follow_the_engine_profile
- Lock: tests/test_client.py::test_prechecks_never_send_a_request
- Lock: tests/test_models.py::test_qwen27b_facts_by_hand

## Source
- agent-dev-harness knowledge card `mlx-vlm-request-model-field-swaps-the-loaded-model` (verified 2026-10-21), item 3
- agent-dev-harness `docs/design/qwen-serve.md` §3 (source reading + measurement)
