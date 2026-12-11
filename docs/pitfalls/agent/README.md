# Knowledge area agent -- Letting models use tools: tool loop, code sandbox, Pi (config, install, relay, sessions, device-profile tool-loop guard)

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/agent.md`
- `docs/design/pi-loop.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/agent/websearch.py`
- `src/local_llm/agent/**`

## Run at least these after a change

- `tests/test_toolloop.py`
- `tests/test_pi.py`
- `tests/test_pi_session.py`
- `tests/test_relay.py`
- `tests/test_sandbox.py`
- `tests/test_pi_loop.py`

## Pitfalls in this area (14 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [agent-client-without-output-cap-is-truncated.md](agent-client-without-output-cap-is-truncated.md) | A client that sends no output cap gets the engine's server default (2048): with thinking on, a turn is truncated and the client exits |
| [agent-clients-judge-retry-by-message-text.md](agent-clients-judge-retry-by-message-text.md) | Agent clients decide retryability from the **message text**: every retryable error from the proxy / relay must carry an English marker |
| [cancel-flag-checked-only-in-wait-loops.md](cancel-flag-checked-only-in-wait-loops.md) | A cancel flag checked only inside wait loops lets new work start after the stop signal |
| [context-preserved-400-is-a-context-budget-problem.md](context-preserved-400-is-a-context-budget-problem.md) | An engine 400 "… context preserved." means one round of tool results blew the context; retrying will 400 again |
| [macos-refuses-memory-rlimits.md](macos-refuses-memory-rlimits.md) | macOS refuses to lower RLIMIT_AS / RLIMIT_DATA: the sandbox's memory cap must be enforced by the parent watching phys_footprint, with spikes missed by polling judged afterwards from the wait4 peak |
| [mlx-vlm-protocol-gaps-with-agent-clients.md](mlx-vlm-protocol-gaps-with-agent-clients.md) | Engine protocol gaps with agent clients: union-typed tool parameters crash streaming parsing mid-call; `/v1/responses` drops custom tools |
| [pi-bash-inherits-process-env-so-extension-secrets-go-in-a-file.md](pi-bash-inherits-process-env-so-extension-secrets-go-in-a-file.md) | Pi's bash reads `process.env` at spawn time: ⛔ never pass extension secrets via env — write them to a 0600 file the extension reads and deletes on load, and drop the env keys |
| [pi-extension-handler-errors-fail-open.md](pi-extension-handler-errors-fail-open.md) | A Pi extension's `tool_result` handler that throws lets the original result reach the model: the guard extension must catch and fail closed itself |
| [pi-strips-at-prefix-before-resolving-paths.md](pi-strips-at-prefix-before-resolving-paths.md) | To fence Pi's file tools to a directory, resolve paths exactly as Pi does (strip `@`, normalize Unicode spaces, join `~/` like node, read-file variants), reject `file://`, then judge the real path |
| [pi-tools-flag-is-a-whitelist.md](pi-tools-flag-is-a-whitelist.md) | Pi's `--tools` is a complete whitelist and an empty list means everything; isolation needs a whole set of flags; keys are written as `$ENV` |
| [relay-close-must-cut-inflight-upstream-before-the-summary.md](relay-close-must-cut-inflight-upstream-before-the-summary.md) | When the local relay shuts down, cut the requests still waiting upstream and let them book before taking the summary — otherwise the engine works for nothing, the last request goes unbooked, and a deadline is reported as "model unavailable" |
| [seatbelt-profile-for-python-needs-root-and-symlink-metadata.md](seatbelt-profile-for-python-needs-root-and-symlink-metadata.md) | A deny-by-default Seatbelt profile for Python must allow `/` itself or dyld aborts; the timezone symlink chain and the framework build's re-exec each need their own allowance |
| [switching-thinking-level-mid-session-drops-the-cache.md](switching-thinking-level-mid-session-drops-the-cache.md) | Switching the thinking level mid-session invalidates the whole prefix cache |
| [toolloop-stop-keeps-the-last-tool-step.md](toolloop-stop-keeps-the-last-tool-step.md) | When the tool loop stops right after a tool-call step, `out.result` is that step's ok result with empty text: check `stop_reason` before judging the answer |

## Pitfalls from other areas that also apply here (cards that say `Also in: agent`)

| Card | One line |
|---|---|
| [client/http-client-connection-close-nulls-conn-sock.md](../client/http-client-connection-close-nulls-conn-sock.md) | With `Connection: close`, `http.client` sets `conn.sock` to `None` after `getresponse()` |
| [client/identical-requests-give-identical-output.md](../client/identical-requests-give-identical-output.md) | Identical requests without a seed produce identical output word for word: retries must change the seed |
| [devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md](../devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md) | Hold a fake engine "busy" with an event gate, not the total of N short sleeps raced against another timeout: under timer coalescing the error accumulates N times |
| [internal/sse-eof-before-end-marker-is-a-transport-failure.md](../internal/sse-eof-before-end-marker-is-a-transport-failure.md) | A stream that ends before its end marker is a transport failure; end markers must be matched as **whole lines** |
| [models/thinking-efforts-are-only-low-medium-xhigh.md](../models/thinking-efforts-are-only-low-medium-xhigh.md) | Thinking levels are only low / medium / xhigh: high and minimal make the engine return 500 |
