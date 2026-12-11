# A deny-by-default Seatbelt profile for Python must allow `/` itself or dyld aborts; the timezone symlink chain and the framework build's re-exec each need their own allowance

## Symptom (measured 2026-11-01 on friday, macOS 27.0.1; `sandbox-exec` running `python -I -S`)

1. `(deny default)` + read access only to the Python install dir / `/System` / `/usr/lib`: the interpreter exits rc 134 (SIGABRT) and **prints nothing**.
   Allowing top-level directories one by one doesn't help; only adding `(literal "/")` (the root directory itself) lets it start.
2. Without global `file-read-metadata`, `zoneinfo.ZoneInfo("Asia/Shanghai")` fails with `No time zone found`: `/usr/share/zoneinfo` and
   `/etc/localtime` are absolute links to `/var/db/timezone/…`, and `/var` itself links to `private/var`; every link in the chain must be lstat-able.
3. Homebrew framework builds: `bin/python3.x` first realpaths its own directory (needs metadata of every ancestor) and then execs
   `Resources/Python.app/Contents/MacOS/Python` (that single exec must be allowed); missing either gives `realpath: …: Operation not permitted`.
4. With only the kernel layer enforcing, `os.system(...)` doesn't raise, it just returns a non-zero status (fork denied); `subprocess` / `os.execv` raise `PermissionError`.
   `pwd.getpwuid()` also fails inside the sandbox (`uid not found`: the user database needs a mach service).
5. Access via `/System/Volumes/Data/Users/<user>/…` (the other path through the firmlink) is denied too: Seatbelt judges canonical paths, so allowing reads of `/System/Library` doesn't leak the data volume.

## Root cause

Seatbelt checks every lookup / exec against the real path resolved by the kernel; dyld, getpath, zoneinfo and the framework launcher each need to read / lstat a few points outside the profile.

## Rule

- The root directory itself and device files: `src/local_llm/agent/sandbox.py::READ_LITERALS`; the timezone link chain: `META_LITERALS`; every ancestor of the readable roots and exec paths
  gets metadata only: `argv_for` + `ancestors`; the extra exec for framework builds: `interpreter`.
- Paths are always passed via `sandbox-exec -D KEY=path`, and the profile text only contains `(param "KEY")` (`profile`): ⛔ never splice paths into the profile text (a quote would rewrite the rules).
- ⛔ No global `file-read-metadata` (it would let code probe whether files under `$HOME` exist, their size and mtime); no `sysctl-read` / `mach-lookup`
  (`os.cpu_count()` is None inside the sandbox; that is expected).
- The kernel layer and the audit hook (`sandbox_child.py`) share the same readable roots (`read_roots`); judge "the process was blocked" by it not running, not just by whether an exception was raised (item 4).

## Locks

- Lock: tests/test_sandbox.py::test_last_expression_is_the_result_and_print_goes_to_stdout — the interpreter starts under the profile
- Lock: tests/test_sandbox.py::test_timezones_and_the_common_stdlib_work_inside_the_sandbox
- Lock: tests/test_sandbox.py::test_profile_denies_by_default_and_has_no_network_or_paths_in_the_text
- Lock: tests/test_sandbox.py::test_starting_processes_is_denied
- Mutation: `sandbox-profile-drops-root-literal`, `sandbox-profile-drops-var-link`
- (Item 3: this machine has no 3.12+ framework-build interpreter; the profile shape was hand-tested with Homebrew 3.11 on 2026-11-01. Item 5 hand-tested.)

## Source

- Bisected rule by rule on friday, 2026-11-01 (code sandbox); this repo: `docs/design/agent.md` §7
