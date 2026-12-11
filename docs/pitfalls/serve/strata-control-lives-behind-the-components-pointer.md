# Do not read Strata's Control version from `terminal/current`: newer releases install it under `components/control/` and point to it via `active.json`

Also in: models

## Symptom
- 2026-12-02 on friday: the 04:20 tick really did upgrade (Control and engine 0.1.70 -> 0.1.72; the DM reported only the engine, Control was not read).
  The later ticks at 11:16 / 16:20 (cron is `20 4,16`; why the 11:16 one ran was not investigated) each stopped the engine for 1-2 minutes (callers got 503),
  `strata update` returned rc 0, the DM said "strata update did not change anything (rc 0 but version unchanged)" and the exit code was 1; after two
  in a row, Control 0.1.72 was recorded in `refused`.
- It had in fact been upgraded long before: `strata --version` = `strata 0.2.24 (build 0.1.72; python … at ~/.local/share/strata/components/control/0.1.72/python/bin/python3)`;
  `components/control/active.json` = `{"version": "0.1.72", "folder": "0.1.72", …}`; `terminal/` only held the originally installed `0.1.70` and `current`.
- The other half of the same root cause: the engine adapter execve'd `terminal/current/serve/server.py` directly (bypassing Strata's handover) => after a
  Control upgrade, this repo's engine still ran the old server.

## Root cause
Strata changed Control's install layout (read 0.1.72's `strata_control/updater.py::update_control` and `strata_cli/handover.py`): `strata update` installs
the new Control into `<root>/components/control/<version>/` and writes the pointer `active.json`, **no longer touching `terminal/`**; the `strata` on PATH
(still the originally installed version) checks the pointer at startup and hands over if the pointed version is newer than itself and its directory is complete.
This repo only read the directory name of `realpath(terminal/current)`.

## Rule
- There is exactly one verdict for "the Control version currently in effect": `src/local_llm/engines/strata_inkling.py::control_now` (ported from Strata's
  `strata_cli/handover.py::find_target`; this repo additionally requires `serve/server.py` to exist and the interpreter to be executable - Strata does not
  check the former, so Strata's CLI still hands over to a version missing it while this repo does not use it; the two are **not** fully identical).
  Engine startup (`serve engine` / `serve bench` both resolve it once per engine start via `engines.pin_dirs`), the auto-updater's version read
  (`serve/strataupdate.py::installed_now`), the model catalog read (`catalog_pin`), rollback (`_roll_back_control`) and "do not stop the engine when Control
  is unusable" (`_mark_unusable_control`) all use it - never assemble `terminal/current` anywhere else.
- **Do not mix up three different "reads"**: what handover uses (`control_now`), what this repo starts the engine with (the same), and what Strata's updater
  considers "installed" (the version in the pointer, as long as the pointed directory is non-empty - regardless of whether that version is usable). So when the
  pointer points at a broken version, Strata only installs a new one and moves the pointer when it says `available` itself (offering something newer than the
  **pointed** version) - `_mark_unusable_control` follows Strata's status; never compare against the terminal version this repo read.
- If the terminal version never hands over at all (VERSION unreadable / source tree; `Control.stuck`) while a pointer exists, no version Strata installs under
  `components/control/` can be used => the Control step is `broken`; do not stop the engine because Strata says `available`.
- Read back after upgrading (`strataupdate._control_after_update`): Strata only runs `--version` on the new package and does not check `serve/server.py`, so the
  new version may be installed but unusable (the read-back falls back to the terminal version, possibly older than before) => treat it as a failed upgrade and
  roll back; never report "upgraded". Only blame problems **introduced by this tick** (read-back identical to the pre-upgrade `Control` = nothing changed ->
  "did not change", not refused).
- Rollback / refusal only covers parts that **actually changed** (`strataupdate.changed_parts`; never substitute "what the plan intended to upgrade"; recovery
  after an interruption uses the pre-upgrade Control saved in the marker): for a part that did not change, do not touch an already-broken pointer (moving it
  changes what Strata considers "installed", and the next tick would stop the engine for Control for nothing), and never refuse a version that was never installed.
- Rolling back Control: if the old version is complete under `components/control/` -> repoint; otherwise relink to `terminal/<old version>` and move the pointer
  away if it still selects the new or an unusable version; read back afterwards to confirm (`strataupdate._roll_back_control`).
- Once "Control is unusable" has been reported (`asked_broken`), it is cleared when Control recovers, so the next breakage is reported again.
- The Inkling engine (shape engine) still lives in `components/shapes/<shape>/engine/`; the neighboring `components/engine/` is Strata's generic engine, not this one (`strataupdate.engine_dir`).
- When Strata changes its layout again, first read its `handover.py` / `updater.py`, then change `control_now`; afterwards run a check-only
  `bin/local-llm serve engine-update --config deploy/friday/serve.json --json` on the host to read back the versions (does not touch the engine).

## Locks
- Lock: tests/test_strataupdate.py::test_new_layout_already_current_does_not_stop_the_engine
- Lock: tests/test_strataupdate.py::test_new_layout_update_is_seen_and_rollback_points_the_pointer_back
- Lock: tests/test_strataupdate.py::test_first_update_into_the_new_layout_rolls_back_to_the_terminal
- Lock: tests/test_engines.py::test_strata_control_follows_the_components_pointer
- Lock: tests/test_engines.py::test_strata_control_hands_over_exactly_when_strata_would
- Lock: tests/test_engines.py::test_strata_required_paths_follow_the_components_pointer
- Lock: tests/test_engines.py::test_one_engine_start_resolves_the_control_once
- Lock: tests/test_strataupdate.py::test_old_layout_rollback_relinks_the_terminal_and_leaves_no_pointer_behind
- Lock: tests/test_strataupdate.py::test_a_rollback_that_does_not_read_back_is_loud
- Lock: tests/test_strataupdate.py::test_a_rollback_whose_previous_control_is_gone_is_loud
- Lock: tests/test_strataupdate.py::test_an_unusable_control_behind_the_pointer_does_not_stop_the_engine
- Lock: tests/test_strataupdate.py::test_every_kind_of_unusable_control_is_broken_and_leaves_the_engine_alone
- Lock: tests/test_strataupdate.py::test_a_terminal_that_never_hands_over_does_not_stop_the_engine
- Lock: tests/test_strataupdate.py::test_an_update_whose_new_control_is_unusable_is_rolled_back_not_reported_as_updated
- Lock: tests/test_strataupdate.py::test_control_after_update_judges_the_readback
- Lock: tests/test_strataupdate.py::test_a_repaired_control_is_forgotten_so_the_next_breakage_is_reported_again
- Lock: tests/test_strataupdate.py::test_an_engine_only_rollback_leaves_a_broken_control_pointer_where_it_was
- Lock: tests/test_strataupdate.py::test_a_failed_repair_of_a_broken_control_is_retried_not_refused
- Lock: tests/test_strataupdate.py::test_a_partial_update_only_rolls_back_and_refuses_what_actually_changed
- Lock: tests/test_strataupdate.py::test_recovering_an_interrupted_update_only_touches_what_actually_changed
- Lock: tests/test_strataupdate.py::test_recovering_an_interrupted_install_of_an_unusable_control_rolls_the_pointer_back
- Lock: tests/test_strataupdate.py::test_changed_parts_reads_what_happened_not_what_was_planned
- Lock: tests/test_strataupdate.py::test_a_broken_control_whose_fix_was_refused_says_so
- Lock: tests/test_strataupdate.py::test_a_success_clears_that_versions_update_error_count
- Lock: tests/test_engines.py::test_strata_version_key_orders_like_strata
- Lock: tests/test_cli_serve.py::test_serve_engine_resolves_the_strata_control_once
- Lock: tests/test_cli_serve.py::test_serve_bench_resolves_the_strata_control_once
- Mutation: `strata-control-terminal-only` · `strata-control-pointer-not-version-checked` · `strata-control-loose-version-compare` · `strata-rollback-symlink-only` ·
  `strata-rollback-keeps-the-pointer` · `strata-rollback-no-readback` · `strata-rollback-always-moves-the-pointer` · `strata-unusable-control-still-stops-the-engine` ·
  `strata-control-{unreadable-version,escape,incomplete}-no-problem` · `strata-control-whole-skips-exec` · `strata-control-stuck-dropped` ·
  `strata-control-source-tree-hands-over` · `strata-version-key-prerelease-rank` · `strata-unusable-control-{trusts-strata-when-stuck,ignores-strata-status}` ·
  `strata-asked-broken-never-cleared` · `strata-update-readback-ignores-{problem,regression}` · `strata-update-readback-blames-old-problem` ·
  `strata-rollback-{ignores,keeps}-unusable-pointer` · `strata-rollback-touches-control-it-did-not-update` ·
  `strata-rollback-{refuses-what-did-not-change,control-from-plan}` · `strata-recover-{by-version-only,ignores-marker-control}` ·
  `strata-changed-parts-version-only` · `strata-broken-refused-message-dead` · `strata-update-errors-never-cleared` ·
  `strata-{engine-start,bench}-unpinned`

## Source
- On-site investigation on friday, 2026-12-02: read the Strata 0.1.72 source plus the host's directories and processes.
  Design doc `docs/design/operations.md` §11.
- 2026-12-05 follow-ups left from round 2 of the 0.8.1 dev-review: Strata updater's notion of "installed", a terminal that never hands over, read-back after
  upgrading, executable interpreter, `serve bench` pinning Control, clearing `asked_broken`.
