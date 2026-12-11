# Knowledge area client -- Stdlib client: failure classes, retries, context budget, reachability, key sources, capability table (and caller contract)

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/client.md`
- `docs/integration/gideon.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/client/websearch.py`
- `src/local_llm/client/**`

## Run at least these after a change

- `tests/test_client.py`
- `tests/test_client_capabilities.py`
- `tests/test_context.py`
- `tests/test_reach.py`
- `tests/test_keysource.py`
- `tests/test_pitfalls_client.py`
- `tests/test_gideon_contract.py`

## Pitfalls in this area (15 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [budget-cut-is-not-a-stall.md](budget-cut-is-not-a-stall.md) | A timeout message must name the limit that actually fired: when the remaining total budget is smaller than the per-phase limit, it is "budget spent", not "no new data for N seconds" |
| [chat-template-kwargs-is-ignored-by-the-engine.md](chat-template-kwargs-is-ignored-by-the-engine.md) | The engine ignores `chat_template_kwargs: {"enable_thinking": …}`: writing it does nothing |
| [correction-round-needs-its-own-context-budget.md](correction-round-needs-its-own-context-budget.md) | "Correct once on validation failure": the second round resends the first answer - material packed to the single-round budget overflows the window on round two |
| [correction-round-rarely-shortens-split-the-batch.md](correction-round-rarely-shortens-split-the-batch.md) | Over-long fields in batch drafting: a correction round rarely shortens them - splitting the batch in half and re-asking works; a token cap alone just truncates |
| [empty-answer-cut-at-the-cap-is-not-corrected.md](empty-answer-cut-at-the-cap-is-not-corrected.md) | If the first round hits the output cap without writing a single character of answer (thinking used up `max_tokens`), a correction round would be truncated again - `Client.run` returns `invalid_output` directly |
| [engine-window-is-not-the-packing-budget.md](engine-window-is-not-the-packing-budget.md) | The engine window is not the packing budget: enlarge the window and every caller that "fills it up" gets slower and times out together |
| [every-call-must-carry-a-priority.md](every-call-must-carry-a-priority.md) | Every call must pass an explicit priority: omitting it falls back to the caller's declared priority, and batch work jumps the queue |
| [http-client-connection-close-nulls-conn-sock.md](http-client-connection-close-nulls-conn-sock.md) | With `Connection: close`, `http.client` sets `conn.sock` to `None` after `getresponse()` |
| [identical-requests-give-identical-output.md](identical-requests-give-identical-output.md) | Identical requests without a seed produce identical output word for word: retries must change the seed |
| [nonstream-header-wait-includes-generation.md](nonstream-header-wait-includes-generation.md) | A non-streaming request's response headers arrive only after the whole generation: a header timeout sized for prefill alone falsely times out any slightly long answer |
| [outside-the-allowlist-is-a-silent-drop.md](outside-the-allowlist-is-a-silent-drop.md) | A machine outside the allowlist gets its packets silently dropped by pf and waits tens of seconds (not a 403) - decide the route by **machine name** before sending |
| [retry-without-a-rounds-time-left-wastes-the-engine.md](retry-without-a-rounds-time-left-wastes-the-engine.md) | Starting another attempt with only tens of seconds left after a preemption / queue timeout wastes the engine: a thinking round cannot finish and is cut by the budget - background batch callers pass `min_attempt_s` |
| [run-blanks-the-text-on-invalid-output.md](run-blanks-the-text-on-invalid-output.md) | `Client.run` blanks the text when the answer is still invalid after one correction - to see what the model last wrote, record it yourself in `validate` |
| [token-estimate-not-bytes-over-4.md](token-estimate-not-bytes-over-4.md) | Estimating Qwen tokens without a tokenizer: "bytes / 4" undercounts by more than half |
| [zero-is-not-missing.md](zero-is-not-missing.md) | Zero is a value, not "missing"; "unreadable" is None, not 0 |

## Pitfalls from other areas that also apply here (cards that say `Also in: client`)

| Card | One line |
|---|---|
| [agent/agent-client-without-output-cap-is-truncated.md](../agent/agent-client-without-output-cap-is-truncated.md) | A client that sends no output cap gets the engine's server default (2048): with thinking on, a turn is truncated and the client exits |
| [agent/context-preserved-400-is-a-context-budget-problem.md](../agent/context-preserved-400-is-a-context-budget-problem.md) | An engine 400 "… context preserved." means one round of tool results blew the context; retrying will 400 again |
| [devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md](../devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md) | Hold a fake engine "busy" with an event gate, not the total of N short sleeps raced against another timeout: under timer coalescing the error accumulates N times |
| [internal/sse-eof-before-end-marker-is-a-transport-failure.md](../internal/sse-eof-before-end-marker-is-a-transport-failure.md) | A stream that ends before its end marker is a transport failure; end markers must be matched as **whole lines** |
| [models/dspark-profile-cannot-see-images.md](../models/dspark-profile-cannot-see-images.md) | The mlx-dspark profile can't see images: images are silently dropped and the model answers NO_IMAGE |
| [models/reasoning-effort-alone-turns-thinking-on.md](../models/reasoning-effort-alone-turns-thinking-on.md) | A top-level `reasoning_effort` alone turns thinking on: with thinking off, ⛔ never send a level field |
| [models/thinking-efforts-are-only-low-medium-xhigh.md](../models/thinking-efforts-are-only-low-medium-xhigh.md) | Thinking levels are only low / medium / xhigh: high and minimal make the engine return 500 |
| [serve/background-must-stream-to-be-preemptible.md](../serve/background-must-stream-to-be-preemptible.md) | Background requests must be sent streaming: a non-streaming one cannot be preempted and the engine generates it to the end |
| [serve/proxy-listens-on-the-lan-address-only.md](../serve/proxy-listens-on-the-lan-address-only.md) | The proxy listens on the LAN address only: even on the host itself, connect to `<lan_addr>`; `127.0.0.1:<proxy port>` is refused |
| [serve/shared-engine-probes-run-at-background-priority.md](../serve/shared-engine-probes-run-at-background-priority.md) | Experiments and long jobs on the shared engine run at background priority - interactive requests never preempt each other |
