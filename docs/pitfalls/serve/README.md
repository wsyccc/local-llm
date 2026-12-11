# Knowledge area serve -- Server: authenticating forwarding proxy, fair scheduling, usage, health checks, pf allowlist, key hashing, probes

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/serve.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/serve/websearch.py`
- `src/local_llm/serve/capabilities.py`
- `src/local_llm/serve/**`

## Run at least these after a change

- `tests/test_capabilities_serve.py`
- `tests/test_proxy.py`
- `tests/test_sched.py`
- `tests/test_usage.py`
- `tests/test_health.py`
- `tests/test_keys.py`
- `tests/test_pf.py`
- `tests/test_probe.py`
- `tests/test_strataupdate.py`
- `tests/test_live_probes.py`
- `tests/test_pitfalls_serve.py`

## Pitfalls in this area (15 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [background-must-stream-to-be-preemptible.md](background-must-stream-to-be-preemptible.md) | Background requests must be sent streaming: a non-streaming one cannot be preempted and the engine generates it to the end |
| [cancel-vs-result-needs-the-setter-in-the-same-lock.md](cancel-vs-result-needs-the-setter-in-the-same-lock.md) | "A counts only if it happens before B": checking the flag once more is not enough, the **setter** must take the same lock |
| [engine-restart-is-a-human-step.md](engine-restart-is-a-human-step.md) | Reloading the engine is expensive: code deploys and config changes never auto-restart it; the health check reports PENDING so a human picks the time |
| [health-probe-timeout-must-outlast-the-upstream-check.md](health-probe-timeout-must-outlast-the-upstream-check.md) | When probing a health endpoint that asks its upstream before answering, the probe timeout must clearly outlast that upstream timeout |
| [macos-pf-anchor-allowlist-facts.md](macos-pf-anchor-allowlist-facts.md) | Source-allowlisting a port with pf on macOS: six measured facts (the first install took the whole service down once) |
| [mlx-vlm-request-model-field-swaps-the-loaded-model.md](mlx-vlm-request-model-field-swaps-the-loaded-model.md) | mlx-vlm: the request's `model` field swaps out the loaded model; prefix cache is off by default and goes to disk when on; no window = the model's native length |
| [omlx-setproctitle-hides-ps-argv.md](omlx-setproctitle-hides-ps-argv.md) | oMLX rewrites its `ps` entry to `omlx-server` via `setproctitle`: the health check cannot compare `ps` argv and must check the process name plus `settings.json` |
| [proxy-listens-on-the-lan-address-only.md](proxy-listens-on-the-lan-address-only.md) | The proxy listens on the LAN address only: even on the host itself, connect to `<lan_addr>`; `127.0.0.1:<proxy port>` is refused |
| [shared-engine-probes-run-at-background-priority.md](shared-engine-probes-run-at-background-priority.md) | Experiments and long jobs on the shared engine run at background priority - interactive requests never preempt each other |
| [simultaneous-deadlines-expire-in-queue-order.md](simultaneous-deadlines-expire-in-queue-order.md) | Queued requests whose deadlines hit at the same moment must expire together, in queue order, under the lock - not in whatever order their threads wake |
| [speculative-engine-is-serial-queue-in-the-proxy.md](speculative-engine-is-serial-queue-in-the-proxy.md) | A speculative-decoding local engine is serial: keep the queue in the proxy, and never preempt the request that was just handed to the engine |
| [starvation-guard-must-count-from-waiting.md](starvation-guard-must-count-from-waiting.md) | A starvation guard that only makes admitted work non-preemptible never fires while higher-priority requests keep the queue full |
| [starved-waiter-must-be-able-to-preempt.md](starved-waiter-must-be-able-to-preempt.md) | A starved request that only waits for a free slot (and never preempts) never catches up when others hold the slot longer than its queue limit |
| [strata-control-lives-behind-the-components-pointer.md](strata-control-lives-behind-the-components-pointer.md) | Do not read Strata's Control version from `terminal/current`: newer releases install it under `components/control/` and point to it via `active.json` |
| [strata-update-check-is-the-only-offer.md](strata-update-check-is-the-only-offer.md) | Only Strata's own updater (`strata update --check`) decides whether an installable update exists: a version in the feed may have no package for this machine, and stopping the engine then changes nothing |

## Pitfalls from other areas that also apply here (cards that say `Also in: serve`)

| Card | One line |
|---|---|
| [agent/agent-clients-judge-retry-by-message-text.md](../agent/agent-clients-judge-retry-by-message-text.md) | Agent clients decide retryability from the **message text**: every retryable error from the proxy / relay must carry an English marker |
| [agent/relay-close-must-cut-inflight-upstream-before-the-summary.md](../agent/relay-close-must-cut-inflight-upstream-before-the-summary.md) | When the local relay shuts down, cut the requests still waiting upstream and let them book before taking the summary — otherwise the engine works for nothing, the last request goes unbooked, and a deadline is reported as "model unavailable" |
| [client/every-call-must-carry-a-priority.md](../client/every-call-must-carry-a-priority.md) | Every call must pass an explicit priority: omitting it falls back to the caller's declared priority, and batch work jumps the queue |
| [client/zero-is-not-missing.md](../client/zero-is-not-missing.md) | Zero is a value, not "missing"; "unreadable" is None, not 0 |
| [devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md](../devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md) | Hold a fake engine "busy" with an event gate, not the total of N short sleeps raced against another timeout: under timer coalescing the error accumulates N times |
| [embedding/macos-mps-memory-not-in-rss.md](../embedding/macos-mps-memory-not-in-rss.md) | On Apple Silicon, MPS / Metal memory is not fully counted in RSS: measure peaks with `footprint`, not `ru_maxrss` / `ps` |
| [internal/sse-eof-before-end-marker-is-a-transport-failure.md](../internal/sse-eof-before-end-marker-is-a-transport-failure.md) | A stream that ends before its end marker is a transport failure; end markers must be matched as **whole lines** |
| [models/mlx-vlm-apc-on-hybrid-qwen-is-exact-snapshots-only.md](../models/mlx-vlm-apc-on-hybrid-qwen-is-exact-snapshots-only.md) | mlx-vlm's prefix cache (APC) on hybrid-attention Qwen is whole snapshots only; its knobs are env-only and invisible in `ps` |
| [models/omlx-a8-prefill-causes-qwen4-long-thinking-loop.md](../models/omlx-a8-prefill-causes-qwen4-long-thinking-loop.md) | oMLX's `a8_prefill_enabled` triggers a repetition loop in Qwen4-35B-A3B-oQ8e's long thinking at temperature 0: production must force it off |
| [models/omlx-thinking-requires-explicit-enable-thinking.md](../models/omlx-thinking-requires-explicit-enable-thinking.md) | When an oMLX model defaults to thinking off, sending only `reasoning_effort` does not turn thinking on: the proxy must add `enable_thinking` explicitly via `ThinkingWire` |
| [models/qwen-reads-repeated-digits-one-short.md](../models/qwen-reads-repeated-digits-one-short.md) | Qwen reading images drops one digit from runs of repeated digits; counting / extracting numbers is unreliable — re-check key numbers in code |
| [models/strata-ignores-top-level-enable-thinking.md](../models/strata-ignores-top-level-enable-thinking.md) | Strata ignores top-level `enable_thinking` and thinks at low when no level is given: when the resident model moves to Strata, the proxy must translate the thinking fields |
