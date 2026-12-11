# Source-allowlisting a port with pf on macOS: six measured facts (the first install took the whole service down once)

Also in: deploy

## Symptom (2026-10-21 on friday, macOS 27.0.1)
First rule set: `table <x> const {…}` / `pass in quick … from <x> port <proxy>` / `block drop in quick … port { proxy, engine }`. Right
after installing it, connections to the proxy from server / rusty / friday itself all timed out, and friday could not reach
`127.0.0.1:<engine>` (proxy -> engine) either - the whole service was down until the three printed "revert" lines were run.

## Root cause (six facts)
1. `block drop in … port X` without `on <interface>` also blocks lo0; **connecting to your own LAN address also goes over lo0** (`route -n get <own address>` -> `interface: lo0`).
2. `set skip on lo0` inside an anchor file: `pfctl -n -a <anchor> -f` accepts it and prints it back - but `set` is a global option of the main ruleset; do not expect it to apply.
3. The pfctl optimizer rewrites inline lists of >= 6 addresses into a table (`table <__automatic_0>` shows up in `pfctl -nv`); disable it with `-o none` when loading.
4. `pfctl -n -v [-a <anchor>] -f <file>` runs without root (parse only) - a syntax check that also shows the expanded rules; usable in tests.
5. `pfctl -E` is reference counted (prints `Token : <n>`, release with `pfctl -X <n>`); only release what you enabled, never someone else's.
6. pfctl resolves host names at load time; if one fails to resolve, the whole rule set fails to load (allowlist IPs only; pitfall `outside-the-allowlist-is-a-silent-drop.md`).

## Rule
- Rules are rendered by `src/local_llm/serve/pf.py::render_rules`: first line passes lo0 (`no state`) -> inline allowlist -> drop everything else; installed as a `com.apple/` sub-anchor, `/etc/pf.conf` untouched.
- Installation is always "baseline before -> install -> self-check after -> on failure keep evidence + auto-revert + recheck after revert"
  (thin orchestration `pf.render_install`, verdict `pf.judge`); never print three commands for a human to paste.
  Evidence is captured before reverting (hit counters from `pfctl -vv -s rules` disappear on revert); the self-check uses a host **outside the allowlist** to confirm it is really blocked.
- Only release pf if we enabled it (keep the token); if the baseline already fails, do not touch pf at all.

## Locks
- Lock: tests/test_pf.py::test_pf_rules_pass_loopback_then_whitelist_then_drop_the_rest
- Lock: tests/test_pf.py::test_pf_rules_judged_on_the_real_pfctl_parser_and_o_none_keeps_long_lists_out_of_tables
- Lock: tests/test_pf.py::test_pf_install_does_not_install_when_the_baseline_already_fails
- Lock: tests/test_pf.py::test_pf_install_failed_after_check_leaves_evidence_reverts_releases_pf_and_rechecks
- Lock: tests/test_pf.py::test_pf_install_does_not_release_a_pf_it_did_not_enable
- Lock: tests/test_pf.py::test_judge_after_needs_every_open_path_and_a_dropped_outsider
- Mutation: `pf-without-the-loopback-pass`

## Source
- agent-dev-harness knowledge card `macos-pf-anchor-allowlist-facts` (verified 2026-10-21)
- agent-dev-harness `docs/design/qwen-serve.md` §4 / §4.0
