# Reloading the engine is expensive: code deploys and config changes never auto-restart it; the health check reports PENDING so a human picks the time

Also in: ops

## Symptom
- The caller's two "restart on new commit" paths reloaded the 27B engine every time (tens of seconds of cold load, cutting in-flight
  generations) - the engine process is execve'd from a repo script, so the restart logic treated it as an ordinary daemon.
  Two of the three streams cut before `[DONE]` came from exactly this.
- Conversely, when the declaration changed (window, `--max-num-seqs`, prefill chunk size, APC env) but the engine was not restarted,
  "the declaration changed but the old one is still running" went unnoticed.

## Root cause
Restarting the engine costs orders of magnitude more than restarting the proxy; "restart when the code changes" is the wrong default for the engine.

## Rule
- A code deploy restarts only the proxy (`docs/design/operations.md`); the engine is never attached to any "restart on commit" automation.
- The health check compares the running engine's command line / `/v1/settings` with the current declaration: a mismatch -> PENDING plus
  the exact `pm2 restart <engine app>` and which host to run it on (`src/local_llm/serve/health.py::judge`).
- Per-tick self-healing only touches `errored` apps; healthy apps, apps stopped by hand and unreadable pm2 state are left alone (`health.tick_state` / `tick`).
- **The only exception**: Strata auto-update (an explicit design decision; `src/local_llm/serve/strataupdate.py::run`) - it acts only when the
  engine is ready and the proxy has no running or queued requests (`wait_idle`), notifies first, always runs the health check after
  upgrading, and always rolls back on failure. Do not extend this exception to code deploys or profile changes.

## Locks
- Lock: tests/test_health.py::test_judge_reports_a_stale_engine_argv_as_pending_with_a_paste_command
- Lock: tests/test_health.py::test_tick_heals_errored_apps_and_writes_an_alert_with_where_and_paste_commands
- Lock: tests/test_health.py::test_tick_state_quiet_when_pm2_unknown_not_deployed_or_stopped_by_hand
- Lock: tests/test_strataupdate.py::test_busy_engine_is_left_alone
- Lock: tests/test_strataupdate.py::test_an_engine_still_loading_is_not_idle
- Mutation: `update-ignores-engine-ready`

## Source
- agent-dev-harness knowledge card `exec-handoff-daemon-excluded-from-code-restart`
- agent-dev-harness `docs/design/qwen-serve.md` §2.4 "needs an engine restart to take effect", knowledge card `sse-eof-before-end-marker-is-a-transport-failure`
