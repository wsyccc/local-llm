# A Pi extension's `tool_result` handler that throws lets the original result reach the model: the guard extension must catch and fail closed itself

## Symptom (reading Pi 1.4.0 source, 2026-11-01)
`core/extensions/runner.js::emitToolResult` wraps every handler in try / catch: a throw only emits an `extension_error`, and **the result passes through unchanged**.
If the guard extension throws while asking the guard for a verdict (guard endpoint disconnected, timeout, unrecognized reply), clipping / withholding silently stops working — it fails open.
On the `tool_call` path a throw makes agent-core return an error result (the call does not run), but don't rely on that: it's an implementation detail of another package.

## Root cause
Pi's design is "a broken extension must not take the session down" — right for observer extensions, but for a security extension it means "allow".

## Rule
- Each of the guard extension's two handlers has its own try / catch that explicitly fails closed: `tool_call` returns `{block: true, reason}`, `tool_result` returns `content` stating "result withheld"
  plus `isError: true` (`src/local_llm/agent/pi/guard_ext.ts`). Only an explicit `block === false` verdict allows.
- The relay's guard endpoint answers unrecognized requests with non-200, and an explicit 500 when the guard itself throws (`_guard` inside `src/local_llm/agent/pi/relay.py::Relay.start`),
  so the extension lands in its catch; the small helper that builds the reason inside the catch must not throw either (a throw inside the catch = original result passes through).
- Python must see when the extension isn't wired up: calls Pi **actually executed** (`tool_execution_end` with `durationMs`) whose toolCallId has no matching guard ask + settle
  → `guard_unavailable` (`src/local_llm/agent/pi/loop.py::_guard_missed`). ⛔ Don't count `tool_execution_start`: Pi also emits start for calls that fail argument validation / sit in truncated messages
  without ever calling the hook, so one bad argument would misreport a healthy round as a broken guard (reproduced with real Pi in dev review round 2).

## Locks
- Lock: tests/test_pi_loop.py::test_real_pi_guard_extension_fails_closed — guard endpoint throws; in real Pi the call is blocked and the result withheld, the model never sees the file contents
- Lock: tests/test_pi_loop.py::test_guard_endpoints_need_the_token_and_refuse_garbage
- Lock: tests/test_pi_loop.py::test_prompt_env_and_extension_hardening — both catches in the extension fail closed (static check; has teeth without Pi installed)
- Lock: tests/test_pi_loop.py::test_req5_pi_exit_code_zero_is_not_success — missed ask → guard_unavailable
- Mutation: `ext-tool-call-fails-open` / `ext-tool-result-fails-open` /
  `relay-guard-endpoint-without-guard` / `loop-ignores-guard-misses` in `devtools/mutation-specs/pitfalls.json`

## Source
- This repo: `docs/design/pi-loop.md` §2 (2026-11-01, from reading Pi's `runner.js::emitToolResult` / `emitToolCall`)
