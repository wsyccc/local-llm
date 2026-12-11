# Pi's bash reads `process.env` at spawn time: ⛔ never pass extension secrets via env — write them to a 0600 file the extension reads and deletes on load, and drop the env keys

## Symptom
- v0.5.0 device profile: the guard token was the relay token, passed to the guard extension via env `LOCAL_LLM_GUARD_TOKEN`. In the device profile the model could have bash run `env`,
  and the token showed up in the output — with it one could POST to the guard endpoint directly and forge the ledger (found in dev review round 2).

## Root cause
- Pi 1.4.0's bash tool spawns each command with env = `getShellEnv()` = `{...process.env, PATH}` (read fresh; `dist/bundle/chunks/chunk-RISAW7OQ.js`,
  called from `chunk-MM3LKT73.js::resolveSpawnContext`) ⇒ anything in the Pi process env is visible to bash children.
- `delete process.env.X` inside the extension is not enough either: on Linux the process's **initial** env is still readable from `/proc/<pid>/environ`
  (on macOS 27, `ps -E` / `ps eww` can't see other processes' env, measured 2026-11-02; don't count on every machine behaving that way).

## Rule
- Secrets the extension needs go into a 0600 file (atomic write); env carries only the **path**; on module load the extension reads it, deletes the file immediately, and removes the related env keys from `process.env`
  (`src/local_llm/agent/pi/guard_ext.ts::takeToken` and the module top level; the protocol is in the header comment "extension env protocol" of `src/local_llm/agent/pi/guard.py`).
  If the file still exists when Python wraps up (the extension never started), Python deletes it (`src/local_llm/agent/pi/session.py::run_once`).
- The extension's token and Pi's own token are two separate keys; each endpoint accepts only its own by path (`relay.Relay.guard_token` / `Relay.token`).
  Pi's own key (the `$ENV` apiKey in `models.json`) has to stay in env — its privileges are designed assuming "bash can read it too" (the relay token can only send
  model requests through the relay, still bounded by request-count / wall-clock budgets).

## Locks
- Lock: tests/test_pi_loop.py::test_real_pi_bash_sees_neither_the_guard_token_nor_the_shared_tmp
- Lock: tests/test_pi_loop.py::test_guard_extension_reads_a_file_token_and_stops_waiting_when_pi_cancels
- Lock: tests/test_pi_loop.py::test_guard_endpoints_need_the_token_and_refuse_garbage
- Mutation: `ext-keeps-guard-env` / `ext-keeps-token-file` / `relay-guard-takes-the-relay-token` in `devtools/mutation-specs/pitfalls.json`

## Source
- Left over from the v0.5.0 device-profile dev review, round 2; 2026-11-02: read Pi 1.4.0 source and verified with a real Pi locally (v0.5.1).
