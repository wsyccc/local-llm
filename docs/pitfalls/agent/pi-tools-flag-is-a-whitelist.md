# Pi's `--tools` is a complete whitelist and an empty list means everything; isolation needs a whole set of flags; keys are written as `$ENV`

## Symptom / facts (Pi 1.4.0, measured 2026-10-24 on rusty)
1. `-ne -e <file.ts>`: `-ne` disables discovered / configured / built-in extensions, but **explicit `-e` paths still load** (TS run directly by jiti).
2. `--tools a,b,c` is a **complete whitelist** and may list only extension-registered tool names ⇒ none of the built-in read / bash / edit / write are given; **an empty list is treated as everything**.
3. Without `--no-mcp -ns -np -nc -na --offline --no-session`, Pi discovers the machine's MCP servers / skills / prompts / context files / sessions and writes to disk.
4. `apiKey` in `models.json` written as `"$<ENV name>"` = read from env at runtime ⇒ no real key on disk; `compat.thinkingFormat: "qwen"` writes the thinking level as a top-level field.
5. In the `--mode json` event stream, `message_update` / `tool_execution_update` are streaming deltas — high volume, low signal — filter them before persisting.

## Rule
- Command line `src/local_llm/agent/pi/runner.py::argv`: every isolation flag present; `tools=None` = Pi's own set; a given list must not be empty (ValueError).
- env `runner.env_for`: strips cloud-model credentials (this run talks only to the local relay); config `agent/pi/config.py::config_files`: `apiKey` is only an env reference.
- Event filter: `runner.NOISY_EVENTS`.

## Locks
- Lock: tests/test_pi.py::test_argv_isolates_the_run_and_only_opens_the_tools_asked_for
- Lock: tests/test_pi.py::test_pi_config_keeps_the_key_out_and_reads_the_model_facts_from_the_server
- Lock: tests/test_pi.py::test_env_strips_cloud_credentials_and_points_pi_at_this_runs_config
- Lock: tests/test_pi.py::test_run_filters_noisy_events_and_keeps_unparsable_lines
- Mutation: `pi-empty-tools-list-passed`

## Source
- agent-dev-harness knowledge card `pi-extension-custom-tools-facts` (verified 2026-10-24)
