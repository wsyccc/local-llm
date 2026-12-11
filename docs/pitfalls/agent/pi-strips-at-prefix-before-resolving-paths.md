# To fence Pi's file tools to a directory, resolve paths exactly as Pi does (strip `@`, normalize Unicode spaces, join `~/` like node, read-file variants), reject `file://`, then judge the real path

## Symptom (2026-11-01, Pi 1.4.0, real Pi + fake engine locally)
The model sends `read {"path": "@/etc/hosts"}`: judged as a plain relative path it is `<cwd>/@/etc/hosts`, inside cwd → allowed; Pi actually reads `/etc/hosts`.
Same family: `~//<path in cwd>` (Python `os.path.join` drops home when the second part is absolute, node `path.join` keeps joining → the fence judges a cwd path while Pi opens one under $HOME);
`file://<cwd>/a` followed by backslash-written `..`, or trailing spaces (Pi uses WHATWG `fileURLToPath`, which `urlsplit` can't replicate → can escape to /etc, found in dev review 2026-11-01);
when a `read` path doesn't exist Pi falls back to the first existing curly-quote / NFD / screenshot AM-PM variant — a symlink named `it’s` in cwd lets `it's/secret` read outside.
Also: judging only by abspath, one symlink in cwd pointing outside escapes in one hop. With lone surrogates (U+D800–DFFF) in a path, Python encodes raw bytes via surrogateescape
while node encodes U+FFFD: a symlink named U+FFFD in cwd pointing outside lets `\udc80/x` bypass the fence (found in dev review round 2).

## Root cause
Before resolving, Pi's file tools run `utils/paths.js::normalizePath` (normalizeUnicodeSpaces + stripAtPrefix + expand only `~` / `~/` + `file://`),
and `read` then tries variants in order via `core/tools/path-utils.js::resolveReadPath`; on open the OS follows symlinks. The path the fence judges is not the path Pi opens.

## Rule
- The fence resolves by Pi's rules: `src/local_llm/agent/pi/guard.py::pi_normalize` / `pi_resolve` (`..` folded literally, like node `path.resolve`;
  `~/` joined like node); `file://` is always out of bounds (rules we can't fully replicate are better rejected); `read` checks the file Pi will really open (`guard.py::pi_read_target`,
  as Pi does: the original path if it exists, otherwise the first existing variant — ⛔ don't unconditionally check all variants: a root directory name containing é / an apostrophe would break every read); paths with lone surrogates
  are blocked as bad input (`guard.py::call_verdict`).
- Then take the real path (follow symlinks; dangling links by target) and check it is inside a root: `guard.py::inside`; write tools have cwd as their only root.
- When bumping Pi (`install.PI_VERSION`), re-read these two Pi source files and only re-pin once they match.

## Locks
- Lock: tests/test_pi_loop.py::test_req3_paths_are_resolved_the_way_pi_resolves_them
- Lock: tests/test_pi_loop.py::test_req3_reads_stay_in_cwd_and_add_dirs_writes_stay_in_cwd
- Lock: tests/test_pi_loop.py::test_real_pi_guard_extension_blocks_and_clips — real Pi reading `@/etc/hosts` is blocked
- Mutation: `guard-keeps-at-prefix` / `guard-skips-read-variants` / `guard-abspath-not-realpath` /
  `guard-home-join-drops-home` / `guard-accepts-file-urls` / `guard-accepts-lone-surrogates` in `devtools/mutation-specs/pitfalls.json`

## Source
- This repo: `docs/design/pi-loop.md` §3 (device-profile Pi tool loop; Pi 1.4.0 source read + real Pi reproduction during implementation, 2026-11-01;
  the `file://` / `~//` cases were found the same day in dev review by differential testing of Pi's `resolveToCwd` against the guard)
