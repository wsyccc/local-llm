# Knowledge area deploy -- Deploy config (one serve.json + pm2 declaration per host)

<!-- Generated file: devtools/kb render. ⛔ Do not edit by hand -- change AREAS / ROUTES / REFERENCE_DOCS in devtools/lib/kb.py or the cards themselves, then run devtools/kb render. Checked by tests/test_kb.py. -->

> Read gate: before writing code in this area, the session must fully read `docs/README.md` (top index), this page, and every doc under "Area design docs" below.
> Which area a path belongs to: `devtools/kb which <path>`; checks in `devtools/lib/kb.py`.

## Area design docs (read gate requires reading them fully)

- `docs/design/deploy-config.md`

## Paths in this area (first matching rule wins; full table `devtools/lib/kb.py::ROUTES`)

- `src/local_llm/serve/deploycfg.py`
- `deploy/**`

## Run at least these after a change

- `tests/test_deploycfg.py`
- `tests/test_deploy_files.py`

## Pitfalls in this area (1 cards; format in `docs/pitfalls/README.md`)

| Card | One line |
|---|---|
| [pm2-freezes-the-callers-env-into-the-app.md](pm2-freezes-the-callers-env-into-the-app.md) | pm2 freezes the env of the shell that ran the command into the app: start it once from a Claude session and the session variables stay on the service forever, surviving restarts |

## Pitfalls from other areas that also apply here (cards that say `Also in: deploy`)

| Card | One line |
|---|---|
| [client/engine-window-is-not-the-packing-budget.md](../client/engine-window-is-not-the-packing-budget.md) | The engine window is not the packing budget: enlarge the window and every caller that "fills it up" gets slower and times out together |
| [client/outside-the-allowlist-is-a-silent-drop.md](../client/outside-the-allowlist-is-a-silent-drop.md) | A machine outside the allowlist gets its packets silently dropped by pf and waits tens of seconds (not a 403) - decide the route by **machine name** before sending |
| [ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md](../ops/pm2-children-block-on-an-external-volume-until-tcc-allows.md) | macOS: a pm2-started process's first read of an external volume blocks in `open()` until someone approves the TCC "Removable Volumes" prompt — the engine shows online but never answers |
| [serve/macos-pf-anchor-allowlist-facts.md](../serve/macos-pf-anchor-allowlist-facts.md) | Source-allowlisting a port with pf on macOS: six measured facts (the first install took the whole service down once) |
| [serve/proxy-listens-on-the-lan-address-only.md](../serve/proxy-listens-on-the-lan-address-only.md) | The proxy listens on the LAN address only: even on the host itself, connect to `<lan_addr>`; `127.0.0.1:<proxy port>` is refused |
