# Only Strata's own updater (`strata update --check`) decides whether an installable update exists: a version in the feed may have no package for this machine, and stopping the engine then changes nothing

## Symptom
- 2026-12-04 on friday (local_llm v0.8.1): the auto-upgrade DM said "control 0.1.73 -> 0.1.74.4, engine stopped" -> "strata update did not change anything (rc 0 but version unchanged)",
  stopping the engine for 1-2 minutes for nothing (callers got 503); the next tick would stop it again for the same version (it only gives up after
  `strataupdate.UPDATE_ERROR_LIMIT` consecutive failures), so every Control version without a Mac package would cost two needless engine stops.
- At the same moment Strata itself said: `strata update --check --json` gave control `{"installed": "0.1.73", "offered": null, "status": "not-in-feed"}`.

## Root cause
This repo read the feed itself and took only `control.version` (0.1.74.4 at the time) without checking whether its `packages` included this platform (that
version shipped only linux-x86_64 / windows-x86_64). Strata's updater picks packages by local platform (`strata_control/updater.py::decide_control`; for the
Inkling engine `shape_engine.py::decide_one` also checks backend / driver / architecture / `min_runtime`); no package for this machine = nothing installed.
Two separate verdicts disagreed: this repo said "yes", Strata said "no", and the engine stop was wasted.

## Rule
- There is exactly one verdict for "is there an installable update" = Strata's updater: `serve/strataupdate.py::strata_check` (runs `check_argv`) -> `parse_check` -> `strata_offers`;
  only parts it marks `strataupdate.STRATA_WILL_INSTALL` may be auto-upgraded / escalated to the owner (`strata_gate`; everything else is recorded as `not_offered`).
  Never read the feed to judge versions yourself.
- When this repo's notion of "installed" differs from Strata's (layout, pointer, ...), Strata wins too: if it says current, do not stop the engine.
- If it cannot be judged (`--check` rc non-zero / unrecognized output = `CheckUnreadable`) => this tick is `skipped` and the engine is not stopped; after
  `strataupdate.CHECK_ERROR_LIMIT` consecutive unreadable ticks, DM the owner once (Strata upgrades itself and its output shape may change; the auto-updater must not stall silently).
- When Strata changes the `--check` output / status words, first read its `updater.py::decide_control` and `shape_engine.py::decide_one`, then change `strata_offers` / `STRATA_WILL_INSTALL`;
  afterwards run a check-only `bin/local-llm serve engine-update --config deploy/friday/serve.json --json` on the host and look at `strata_status`.

## Locks
- Lock: tests/test_strataupdate.py::test_a_control_without_a_package_for_this_machine_does_not_stop_the_engine
- Lock: tests/test_strataupdate.py::test_the_friday_check_verbatim_does_nothing
- Lock: tests/test_strataupdate.py::test_when_strata_reads_the_installed_version_differently_strata_wins
- Lock: tests/test_strataupdate.py::test_strata_gate_only_lets_through_what_strata_will_install
- Lock: tests/test_strataupdate.py::test_strata_offers_read_what_the_strata_updater_says
- Lock: tests/test_strataupdate.py::test_parse_check_refuses_what_it_cannot_read
- Lock: tests/test_strataupdate.py::test_an_unreadable_strata_check_skips_the_beat_and_speaks_up_once
- Mutation: `strata-gate-dropped` · `strata-gate-ignores-status` · `strata-offers-feed-version-not-platform` · `strata-check-rc-ignored` ·
  `strata-check-unreadable-is-silent` (`devtools/mutation-specs/pitfalls.json`)

## Source
- On-site investigation on friday, 2026-12-04: read the `updater.py` / `shape_engine.py` of Strata 0.2.25 / Control 0.1.73 and ran `strata update --check --json`
  on the host; at the same moment the v0.8.1 check-only run judged "0.1.73 -> 0.1.74.4 auto" while the new code judged `current`.
  Design doc `docs/design/operations.md` §11.
