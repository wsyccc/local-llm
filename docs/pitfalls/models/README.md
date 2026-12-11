# Knowledge area models -- Generation model profiles (single source of model facts) and engine adapters

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/models/qwen4-35b-a3b-oq8e.md`
- `docs/models/inkling-2-mini-sq20.md`
- `docs/models/qwen3.8-27b-8bit.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/serve/capabilities.py`
- `src/local_llm/models/**`
- `src/local_llm/engines/**`

## Run at least these after a change

- `tests/test_capabilities_serve.py`
- `tests/test_models.py`
- `tests/test_engines.py`

## Pitfalls in this area (8 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [dspark-profile-cannot-see-images.md](dspark-profile-cannot-see-images.md) | The mlx-dspark profile can't see images: images are silently dropped and the model answers NO_IMAGE |
| [mlx-vlm-apc-on-hybrid-qwen-is-exact-snapshots-only.md](mlx-vlm-apc-on-hybrid-qwen-is-exact-snapshots-only.md) | mlx-vlm's prefix cache (APC) on hybrid-attention Qwen is whole snapshots only; its knobs are env-only and invisible in `ps` |
| [omlx-a8-prefill-causes-qwen4-long-thinking-loop.md](omlx-a8-prefill-causes-qwen4-long-thinking-loop.md) | oMLX's `a8_prefill_enabled` triggers a repetition loop in Qwen4-35B-A3B-oQ8e's long thinking at temperature 0: production must force it off |
| [omlx-thinking-requires-explicit-enable-thinking.md](omlx-thinking-requires-explicit-enable-thinking.md) | When an oMLX model defaults to thinking off, sending only `reasoning_effort` does not turn thinking on: the proxy must add `enable_thinking` explicitly via `ThinkingWire` |
| [qwen-reads-repeated-digits-one-short.md](qwen-reads-repeated-digits-one-short.md) | Qwen reading images drops one digit from runs of repeated digits; counting / extracting numbers is unreliable — re-check key numbers in code |
| [reasoning-effort-alone-turns-thinking-on.md](reasoning-effort-alone-turns-thinking-on.md) | A top-level `reasoning_effort` alone turns thinking on: with thinking off, ⛔ never send a level field |
| [strata-ignores-top-level-enable-thinking.md](strata-ignores-top-level-enable-thinking.md) | Strata ignores top-level `enable_thinking` and thinks at low when no level is given: when the resident model moves to Strata, the proxy must translate the thinking fields |
| [thinking-efforts-are-only-low-medium-xhigh.md](thinking-efforts-are-only-low-medium-xhigh.md) | Thinking levels are only low / medium / xhigh: high and minimal make the engine return 500 |

## Pitfalls from other areas that also apply here (cards that say `Also in: models`)

| Card | One line |
|---|---|
| [agent/mlx-vlm-protocol-gaps-with-agent-clients.md](../agent/mlx-vlm-protocol-gaps-with-agent-clients.md) | Engine protocol gaps with agent clients: union-typed tool parameters crash streaming parsing mid-call; `/v1/responses` drops custom tools |
| [agent/switching-thinking-level-mid-session-drops-the-cache.md](../agent/switching-thinking-level-mid-session-drops-the-cache.md) | Switching the thinking level mid-session invalidates the whole prefix cache |
| [client/chat-template-kwargs-is-ignored-by-the-engine.md](../client/chat-template-kwargs-is-ignored-by-the-engine.md) | The engine ignores `chat_template_kwargs: {"enable_thinking": …}`: writing it does nothing |
| [client/engine-window-is-not-the-packing-budget.md](../client/engine-window-is-not-the-packing-budget.md) | The engine window is not the packing budget: enlarge the window and every caller that "fills it up" gets slower and times out together |
| [serve/mlx-vlm-request-model-field-swaps-the-loaded-model.md](../serve/mlx-vlm-request-model-field-swaps-the-loaded-model.md) | mlx-vlm: the request's `model` field swaps out the loaded model; prefix cache is off by default and goes to disk when on; no window = the model's native length |
| [serve/speculative-engine-is-serial-queue-in-the-proxy.md](../serve/speculative-engine-is-serial-queue-in-the-proxy.md) | A speculative-decoding local engine is serial: keep the queue in the proxy, and never preempt the request that was just handed to the engine |
| [serve/strata-control-lives-behind-the-components-pointer.md](../serve/strata-control-lives-behind-the-components-pointer.md) | Do not read Strata's Control version from `terminal/current`: newer releases install it under `components/control/` and point to it via `active.json` |
