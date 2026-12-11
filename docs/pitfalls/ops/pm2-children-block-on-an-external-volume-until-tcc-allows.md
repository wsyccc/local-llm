# macOS: a pm2-started process's first read of an external volume blocks in `open()` until someone approves the TCC "Removable Volumes" prompt — the engine shows online but never answers

Also in: deploy

## Symptom (2026-11-29 on friday, during the switch to Inkling)
- Model files live on the external volume `/Volumes/Models`; after `pm2 start` the engine app is `online`, but the Strata server process never spawns its `strata-inkling` child, writes no logs,
  and `:18081` refuses connections; the proxy's `/healthz` reports `ConnectionRefusedError`. `sample <pid>` shows the main thread stuck in `_io_FileIO___init__` (i.e. `open()`).
- The same run config and command started from a Claude / terminal shell is ready in 8 s (that's how it was tested in the maintenance window).
- A tiny probe that only reads files, started under pm2: files on the internal disk read instantly, `open()` on the external volume blocks > 5 s.

## Root cause
macOS privacy permissions (TCC) are judged by the "responsible program": pm2's children are attributed to the pm2 daemon's node (on friday: `~/.nvm/versions/node/<version>/bin/node`,
launched by launchd's `pm2.user.plist`). It lacks "Files and Folders → Removable Volumes" / Full Disk Access, so on first touching the external volume the system shows a prompt waiting for "Allow",
and `open()` simply blocks (no error). The terminal / Claude had already been granted that permission, so manually started processes were fine.

## Rule
- On hosts whose model files are on an external volume: before going live, grant "Full Disk Access" to the node that runs pm2 (or click "Allow" on the prompt) — **one-time**, needs a human.
- Before `serve engine` starts, it test-reads every file it needs with a time limit (`src/local_llm/cli.py::blocked_paths`, limit `cli.READ_PROBE_TIMEOUT_S`): blocked → rc 3,
  and the pm2 log states which files, that it's most likely TCC, and which node needs the permission (⛔ never let the engine just hang silently; iron rule 7).
- Workaround (permission not yet granted): start a Strata instance from a shell that has the permission, with the same run config / engine key (that's how service was restored on 2026-11-29), but it isn't managed by pm2:
  if it crashes / the host restarts it won't come back, and the operator's periodic health check won't alert on the engine app being stopped — hand it back to pm2 once the permission is granted.

## Locks
- Lock: tests/test_cli_serve.py::test_blocked_paths_reports_a_file_whose_open_hangs
- Lock: tests/test_cli_serve.py::test_serve_engine_writes_the_run_config_then_execs_strata
- Mutation: `engine-skips-read-probe`

## Source
- 2026-11-29 switch to Inkling on friday: `docs/design/operations.md` §12, `docs/models/inkling-2-mini-sq20.md` §1
