# oMLX rewrites its `ps` entry to `omlx-server` via `setproctitle`: the health check cannot compare `ps` argv and must check the process name plus `settings.json`

## Symptom
- After oMLX 0.8.5 went live on `friday` on 2026-12-05, `local-llm-engine` was running and `/healthz` returned `200 healthy`, but
  `bin/local-llm serve check` reported `local-llm-engine[argv] PENDING`, with every CLI argument missing.
- `ps -o command= -p <pid>` showed only `omlx-server`: at startup oMLX calls `omlx/process_title.py::set_process_title`,
  which overwrites the process command line with `setproctitle`.

## Root cause
On macOS `setproctitle` rewrites the kernel's process argument area directly, so `ps -o command=` cannot see the original CLI flags; but at
startup oMLX saves the effective CLI arguments to `<base_path>/settings.json` (`Saved CLI arguments to settings.json`).

## Rule
- `engines/omlx.py` declares `PS_TITLE = "omlx-server"` and provides `live_settings_want` / `extract_live_settings` (only 7 non-sensitive CLI arguments;
  never reads the `auth` block).
- When `health.judge` sees `engine_ps_title` it checks that the process name equals the declared value (catching an old Strata / mlx-vlm process that
  was never restarted), while `settings_drift` compares the 7 non-sensitive fields in `settings.json` and `files_drift` still compares `model_settings.json`.

## Locks
- Lock: tests/test_health.py::test_judge_argv_and_live_settings_for_engines_that_setproctitle
- Lock: tests/test_engines.py::test_omlx_live_settings_extract_ignores_auth_and_tracks_cli_flags
- Mutation: `omlx-ps-title-dropped`

## Source
- First `serve check` after oMLX 0.8.5 went live on friday, 2026-12-05
