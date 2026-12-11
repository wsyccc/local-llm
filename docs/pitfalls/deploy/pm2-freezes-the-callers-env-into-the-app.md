# pm2 freezes the env of the shell that ran the command into the app: start it once from a Claude session and the session variables stay on the service forever, surviving restarts

Also in: ops, internal

## Symptom
- 2026-11-01 on friday: the pm2 env of `local-llm-engine` / `local-llm-proxy` each held 13 frozen Claude session variables (`CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`,
  `CLAUDE_CODE_MESSAGING_SOCKET` / `_TOKEN`, `CLAUDE_CONFIG_DIR`, `CLAUDE_PID` …), from a `pm2 start` typed inside a dispatched agent session on 2026-10-25;
  the messaging socket was long gone; after `pm2 save`, both apps in `~/.pm2/dump.pm2` carried these keys too (checked by key name only).
  The same env also held dispatch markers such as `HARNESS_AUTODEV_DISPATCH` (added to the name table on 2026-11-02, see Source).
- Every child the services spawn (the proxy's periodic `hash_refresh_cmd`, the engine) inherits them.

## Root cause
When the pm2 CLI starts an app it merges **the caller shell's entire env** into the app (pm2 7.1.0 `lib/Common.js::prepareAppConf`; only `filter_env` can filter);
`pm2 restart|reload|startOrReload <ecosystem>` and `--update-env` go through `safeExtend({}, process.env)` in `API._operate`, which does **not** apply `filter_env`;
daemon-side restart uses `Utility.extend` (add / overwrite only, never delete) ⇒ frozen keys are only washed out by `pm2 delete` + `pm2 start` (verified 2026-11-01 with a temporary `PM2_HOME`).

## Rule
- Each app's `filter_env` in the ecosystem includes the session family (name table `src/local_llm/_internal/nodebin.py::SESSION_ENV_TOKENS`, mirroring the dev harness's
  `lib/agentkit/childenv.py::PM2_FILTER_TOKENS`; pm2 filters by substring, `nodebin.is_session_key` has the same semantics). The dispatch marker `HARNESS_AUTODEV_DISPATCH`
  is in the table too: the harness strips it only at the pm2 boundary (`PM2_ONLY_EXACT`, kept for child agents), and this repo's table is used only at the pm2 boundary, so it is included.
- Code in this repo always runs pm2 via `nodebin.node_env` (strips the session family); before typing pm2 by hand run `eval "$(bin/local-llm serve pm2-env --unset-sh)"`; deploying new code is only `pm2 restart <app name>`.
- To check for frozen keys look at both layers (`nodebin.frozen_session_keys`: top-level `pm2_env` ∪ `pm2_env.env`); inspect with `bin/local-llm serve pm2-env`;
  to wash: in a quiet window `pm2 delete` + `pm2 start <ecosystem> --only <those apps>` (`docs/design/operations.md` §1.1).

## Locks
- Lock: tests/test_deploy_files.py::test_ecosystem_filters_the_claude_session_family_from_every_app
- Lock: tests/test_deploy_files.py::test_frozen_session_keys_look_at_both_layers_of_pm2_env
- Lock: tests/test_health.py::test_pm2_is_run_without_the_claude_session_family
- Lock: tests/test_cli_serve.py::test_serve_pm2_env_reports_frozen_session_keys_by_name
- Mutation: `ecosystem-drops-the-session-filter` · `node-env-keeps-the-session-family` · `frozen-keys-only-inner-env` ·
  `session-table-drops-the-dispatch-marker`

## Source
- The local-llm-* apps on friday held frozen session variables (the same issue on the harness side: knowledge card `pm2-restart-merges-env-never-drops-keys`);
  key names checked 2026-11-01 (names only). The name table follows the dev harness's table: `HARNESS_AUTODEV_DISPATCH` added 2026-11-02
  (stripped only at the pm2 boundary); whether other session leftovers such as `GIT_EDITOR` join the table is decided on the harness side and mirrored here.
