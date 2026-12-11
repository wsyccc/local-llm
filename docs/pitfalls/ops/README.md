# Knowledge area ops -- CLI entry points and operations (serve subcommands, code swaps, switches, health checks)

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/operations.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/cli.py`
- `src/local_llm/__main__.py`
- `bin/**`

## Run at least these after a change

- `tests/test_cli_serve.py`

## Pitfalls in this area (1 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [pm2-children-block-on-an-external-volume-until-tcc-allows.md](pm2-children-block-on-an-external-volume-until-tcc-allows.md) | macOS: a pm2-started process's first read of an external volume blocks in `open()` until someone approves the TCC "Removable Volumes" prompt — the engine shows online but never answers |

## Pitfalls from other areas that also apply here (cards that say `Also in: ops`)

| Card | One line |
|---|---|
| [deploy/pm2-freezes-the-callers-env-into-the-app.md](../deploy/pm2-freezes-the-callers-env-into-the-app.md) | pm2 freezes the env of the shell that ran the command into the app: start it once from a Claude session and the session variables stay on the service forever, surviving restarts |
| [devtools/release-tag-must-be-on-remote-main.md](../devtools/release-tag-must-be-on-remote-main.md) | A release tag must be on remote main: in a repo where only the tag was pushed, callers' pip install by tag dies at `git rev-parse HEAD` |
| [serve/engine-restart-is-a-human-step.md](../serve/engine-restart-is-a-human-step.md) | Reloading the engine is expensive: code deploys and config changes never auto-restart it; the health check reports PENDING so a human picks the time |
