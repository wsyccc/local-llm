# A release tag must be on remote main: in a repo where only the tag was pushed, callers' pip install by tag dies at `git rev-parse HEAD`

Also in: ops

## Symptom
- 2026-10-25 on friday, this repo's v0.1.0: `pip install "local-llm @ git+https://github.com/your-github/local-llm.git@v0.1.0"` →
  `× git rev-parse HEAD did not run successfully … fatal: ambiguous argument 'HEAD': unknown revision` → `Failed to build 'local-llm'`.
- `git ls-remote` showed `refs/tags/v0.1.0`, but the remote had no branch at all (pushing main had been blocked at the time, so only the tag was pushed).

## Root cause
pip first runs `git clone <url>` (without `--branch`) and then `git checkout <tag>`; with no default branch on the remote ⇒ the clone has no HEAD, and pip asks
`rev-parse HEAD` before checkout and fails. GitHub's default branch is the first branch pushed, so a new repo with only a tag always hits this.
The other half of the same shape: a tag pointing at a commit not merged into main ⇒ the version callers pin doesn't exist on the mainline, and the next release from main "drops" its changes.

## Rule
- Before pushing `vX.Y.Z`, that commit must already be on remote `main` (or push main in the same push: `git push origin <branch>:main vX.Y.Z`).
  Machine gate `devtools/lib/prepush.py::tag_on_main_problems`: remote main is taken from `refs/heads/main` in the same push, otherwise asked fresh from
  `git ls-remote` (⛔ never trust local `origin/main`, it may be stale); if it can't decide, it blocks.
- The other two release rules (tag == `__version__`, CHANGELOG has that section) remain in `release.py`.
- Whether callers need to bump their pin: write it in that CHANGELOG section's "What callers need to do".

## Locks
- Lock: tests/test_devtools_githooks.py::test_pre_push_release_tag_must_be_on_remote_main

## Source
- agent-dev-harness knowledge card `pip-git-tag-install-needs-a-remote-default-branch` (verified 2026-10-25 on friday).
- Since 2026-10-25 this repo's own pre-push turns "main first, then the tag" into a hard gate.
