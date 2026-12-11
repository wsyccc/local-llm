# -*- coding: utf-8 -*-
"""local_llm.agent.sandbox -- let the model **write Python and have code compute the result** (counts / sums / date diffs / table stats).

    from local_llm.agent import sandbox as SB, toolloop as TL
    ok, why = SB.available()                                    # can this machine run the sandbox? (if not, don't offer the tool)
    tool = SB.python_tool(inputs={"orders.csv": csv_text})      # opt-in per call: this round's input data goes read-only into the sandbox's input/
    out = TL.run(client, msgs, [tool], purpose="me.stats", max_tokens=1500, budget_s=300, priority="interactive", max_steps=6)
    r = SB.run_python("len(open('input/orders.csv').read().splitlines())", inputs={"orders.csv": csv_text})
    r.ok / r.kind / r.result / r.stdout / r.error

## Rules (all criteria live here; design doc `docs/design/agent.md` section 7)
- **Separate process**: inside `sandbox-exec` (macOS Seatbelt, kernel level) start the real binary of the caller's own interpreter (`interpreter()`),
  `-I -S -B -u -X utf8`: standard library only (no site-packages, no PYTHON* env). The child is its own process group and the whole group is KILLed
  (`_internal/proctree.killtree`). The env is built fresh and minimal (`child_env`; no key from the caller's env is ever passed in).
- **Walls** (`profile`, deny by default): read = Python install + system libs / dyld cache / time zones + package-manager lib dirs + this run's root (inputs under `input/`);
  write = /dev/null only; no network, no subprocesses, no `$HOME`, nothing else. The rule text only contains `(param "…")`; paths are passed via `-D` (no string splicing, no escaping).
- **Second layer**: the child bootstrap (`sandbox_child.py`) installs an audit hook over the same readable roots (`read_roots`); a violation raises PermissionError
  on the spot, saying the sandbox denied it. Each layer has its own test lock (either layer alone still blocks).
- **Resource limits** (`Limits`; default `LIMITS`, callers pass per call): wall clock (parent watches), CPU time (child RLIMIT_CPU), memory (the parent reads
  phys_footprint every `POLL_S` and KILLs when over -- macOS refuses to lower RLIMIT_AS / RLIMIT_DATA; pitfall card
  `docs/pitfalls/agent/macos-refuses-memory-rlimits.md`), stdout + stderr bytes (the parent counts while reading and KILLs when over).
- **Result classification** (`classify`, `KINDS`): each limit has its own kind and one clear error (`message`); cannot start = `unavailable`; never falls back to running unisolated.
- **Inputs**: explicitly given by the caller as `{relative path: str | bytes | PathLike}` (PathLike = read that file's bytes); placed read-only under `input/` in this run's root,
  and the whole root is deleted afterwards. Names may not be absolute or contain `..` (`normalize_inputs`; programming error = ValueError).
- Cancel: `cancel` set before the process starts -> it never starts; set while running -> the process group is reaped (pitfall card `cancel-flag-checked-only-in-wait-loops.md`).
- Platform: macOS only (the host and the callers' Macs); elsewhere `available()` says no and `python_tool` raises `SandboxUnavailable`.
"""
from __future__ import annotations

import dataclasses
import json
import os
import pwd
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import PurePosixPath
from typing import Dict, List, Mapping, Optional, Sequence, Tuple, Union

from local_llm._internal import proctree
from local_llm.agent import toolloop as TL

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
#: Tool name given to the model.
TOOL_NAME = "run_python"
#: Subdirectory of the root holding input files (the model code's cwd is the root).
INPUT_DIRNAME = "input"
#: Parent watchdog polling interval (seconds): wall clock, cancel, output overflow, memory.
POLL_S = 0.02
#: Max time to wait to reap the process after KILL (seconds).
REAP_WAIT_S = 10.0
#: Max bytes read from the result channel (the bootstrap already truncated per `Limits.result_chars` / traceback cap).
RESULT_PIPE_MAX_BYTES = 1_000_000

#: System directories Python needs to read (dyld shared cache, system frameworks / libs, tz database).
SYSTEM_READ_ROOTS = ("/System/Library", "/System/Volumes/Preboot/Cryptexes", "/System/Cryptexes", "/usr/lib",
                     "/private/var/db/dyld", "/private/var/db/timezone")
#: Dynamic libs installed by the package manager (the interpreter's extension modules link here: openssl / mpdecimal / xz …); only opt / Cellar, never etc / var.
LIB_READ_ROOTS = ("/opt/homebrew/opt", "/opt/homebrew/Cellar", "/usr/local/opt", "/usr/local/Cellar")
#: Individual readable files: dyld needs to read the root directory itself when starting (without it the interpreter aborts with rc 134 and no output), plus a few device files.
READ_LITERALS = ("/", "/dev/null", "/dev/urandom", "/dev/random")
#: Single paths that only get metadata: every link in the time-zone symlink chain must be lstat-able (`/usr/share/zoneinfo`, `/etc/localtime` point at
#: absolute paths under `/var/db/timezone/…`, and `/var` itself links to `private/var`; miss one and zoneinfo finds no time zone at all).
#: Readable roots and their ancestors also get metadata only (`ancestors`).
META_LITERALS = ("/var", "/usr/share/zoneinfo", "/etc/localtime", "/private/etc/localtime")

KIND_OK = "ok"
KIND_EXCEPTION = "exception"          # the code raised (traceback returned)
KIND_SYNTAX = "syntax_error"          # the code does not compile
KIND_DENIED = "denied"                # the sandbox denied an access (network / subprocess / reading outside input / writing files / ctypes)
KIND_TIMEOUT = "timeout"              # wall clock exceeded
KIND_CPU = "cpu_limit"                # CPU time exceeded
KIND_MEMORY = "memory_limit"          # memory exceeded
KIND_OUTPUT = "output_limit"          # stdout + stderr exceeded
KIND_CRASHED = "crashed"              # exited without returning a result (segfault, os._exit …)
KIND_UNAVAILABLE = "unavailable"      # sandbox cannot start (unsupported platform / sandbox-exec unusable / already inside another sandbox)
KIND_CANCELLED = "cancelled"          # cancelled by the caller
KINDS = (KIND_OK, KIND_EXCEPTION, KIND_SYNTAX, KIND_DENIED, KIND_TIMEOUT, KIND_CPU, KIND_MEMORY, KIND_OUTPUT,
         KIND_CRASHED, KIND_UNAVAILABLE, KIND_CANCELLED)
_KILLED_KIND = {"cancel": KIND_CANCELLED, "output": KIND_OUTPUT, "memory": KIND_MEMORY, "wall": KIND_TIMEOUT}

_MB = 1024 * 1024
#: libproc `proc_pid_rusage` `RUSAGE_INFO_V0` struct: after uuid[16] come 10 uint64s; phys_footprint is the 8th.
_RUSAGE_INFO_V0 = 0
_RUSAGE_V0_SIZE = 96
_FOOTPRINT_OFFSET = 72
#: Unit of `wait4`'s `ru_maxrss`: bytes on macOS (KB on Linux, but this module is macOS-only).
_MAXRSS_UNIT = 1


class SandboxUnavailable(RuntimeError):
    """The sandbox cannot run on this machine (`python_tool` raises at construction; `run_python` does not raise, it returns `kind="unavailable"`)."""


@dataclasses.dataclass(frozen=True)
class Limits:
    wall_s: float           # wall clock (seconds; includes interpreter startup)
    cpu_s: int              # CPU time (seconds, all threads combined)
    mem_mb: int             # physical memory footprint (phys_footprint, MB)
    output_bytes: int       # stdout + stderr combined (bytes)
    result_chars: int       # max chars of the last expression's repr returned

    def __post_init__(self):
        for f in dataclasses.fields(self):
            v = getattr(self, f.name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                raise ValueError("Limits.%s must be positive (got %r)" % (f.name, v))
            if f.name != "wall_s" and not isinstance(v, int):
                raise ValueError("Limits.%s must be a positive integer (got %r)" % (f.name, v))


#: Default limits (callers wanting others pass `Limits(...)` per call).
LIMITS = Limits(wall_s=20.0, cpu_s=10, mem_mb=512, output_bytes=16_000, result_chars=2_000)


@dataclasses.dataclass
class Outcome:
    kind: str                                   # ∈ KINDS
    error: str = ""                             # one clear error (empty when ok)
    stdout: str = ""
    stderr: str = ""
    result: Optional[str] = None                # repr of the last expression (not an expression / value None -> None)
    exc_type: str = ""
    traceback: str = ""
    denied: List[dict] = dataclasses.field(default_factory=list)   # accesses blocked by the sandbox [{what, target}], in order
    rc: Optional[int] = None                    # child exit code (killed by signal = negative signal number)
    wall_s: float = 0.0
    cpu_s: Optional[float] = None
    peak_mem_mb: Optional[float] = None         # max phys_footprint seen by the watchdog

    @property
    def ok(self) -> bool:
        return self.kind == KIND_OK

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["ok"] = self.ok
        return d


# ── Platform and interpreter ─────────────────────────────────────────────────────

_LIBPROC = None


def footprint_bytes(pid: int) -> Optional[int]:
    """A process's current phys_footprint (Activity Monitor's "Memory" column, incl. compressed). Unreadable -> None (unknown, NOT 0). macOS only."""
    global _LIBPROC
    if sys.platform != "darwin":
        return None
    try:
        import ctypes  # noqa: PLC0415 -- parent only; forbidden inside the sandbox
        if _LIBPROC is None:
            lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            lib.proc_pid_rusage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
            lib.proc_pid_rusage.restype = ctypes.c_int
            _LIBPROC = lib
        buf = ctypes.create_string_buffer(_RUSAGE_V0_SIZE)
        if _LIBPROC.proc_pid_rusage(int(pid), _RUSAGE_INFO_V0, buf) != 0:
            return None
        return int(struct.unpack_from("<Q", buf.raw, _FOOTPRINT_OFFSET)[0])
    except (OSError, AttributeError, ValueError, ImportError):
        return None


def interpreter() -> Tuple[str, str, List[str]]:
    """-> `(real interpreter binary, Python install dir, paths allowed to exec)`. A venv python is a symlink -> resolve it; a framework build (Homebrew)
    `bin/python3.x` execs `Resources/Python.app/Contents/MacOS/Python` once more, so both are allowed."""
    exe = os.path.realpath(sys.executable) if sys.executable else ""
    home = os.path.realpath(sys.base_prefix) if sys.base_prefix else ""
    execs = [exe] if exe else []
    app = os.path.join(home, "Resources", "Python.app", "Contents", "MacOS", "Python") if home else ""
    if app and os.path.isfile(app):
        execs.append(os.path.realpath(app))
    return exe, home, execs


def available() -> Tuple[bool, str]:
    """Can this machine run the sandbox? -> `(ok, why not)`. Static checks only (no process started); being inside another sandbox is only detected
    by a real run (`run_python` returns `unavailable`; health check via `local-llm sandbox check`)."""
    if sys.platform != "darwin":
        return False, "macOS only (sandbox-exec); this machine is %s" % sys.platform
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return False, "%s not found" % SANDBOX_EXEC
    exe, home, _ = interpreter()
    if not exe or not os.path.isfile(exe) or not home or not os.path.isdir(home):
        return False, "cannot find the current interpreter's real binary / install dir (sys.executable=%r)" % sys.executable
    user_home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    if home == "/" or user_home == home or user_home.startswith(home.rstrip("/") + "/"):
        return False, "Python is installed in $HOME itself or an ancestor (%s): its whole tree is readable = $HOME readable too; use an interpreter installed elsewhere" % home
    if footprint_bytes(os.getpid()) is None:
        return False, "cannot read process memory usage (libproc proc_pid_rusage) -- the memory limit cannot be enforced"
    return True, ""


def ancestors(path: str) -> List[str]:
    """`/a/b/c` -> `["/a", "/a/b"]` (excluding `/` and the path itself)."""
    parts = [p for p in path.split("/") if p]
    return ["/" + "/".join(parts[:i]) for i in range(1, len(parts))]


def read_roots(root: str) -> List[str]:
    """Directories readable in this run (shared by the kernel rules and the audit hook): Python install + this run's root + system dirs + present lib dirs."""
    _, home, _ = interpreter()
    libs = [os.path.realpath(p) for p in LIB_READ_ROOTS if os.path.isdir(p)]
    out: List[str] = []
    for p in [home, os.path.realpath(root)] + list(SYSTEM_READ_ROOTS) + libs:
        if p and p not in out:
            out.append(p)
    return out


def profile(*, exec_paths: Sequence[str], read_subpaths: Sequence[str], read_literals: Sequence[str],
            meta_literals: Sequence[str]) -> Tuple[str, Dict[str, str]]:
    """Seatbelt rules -> `(rule text, -D args)` (pure). Deny by default; the rules only contain `(param "…")`, no path is spliced into the text.
    No network allow rule may ever appear."""
    params: Dict[str, str] = {}

    def refs(prefix: str, items: Sequence[str]) -> List[str]:
        out = []
        for p in items:
            k = "%s%d" % (prefix, len([x for x in params if x.startswith(prefix)]))
            params[k] = p
            out.append('(param "%s")' % k)
        return out
    lines = ["(version 1)", "(deny default)"]
    lines.append("(allow process-exec %s)" % " ".join("(literal %s)" % r for r in refs("X", exec_paths)))
    reads = ["(subpath %s)" % r for r in refs("R", read_subpaths)] + \
            ["(literal %s)" % r for r in refs("L", read_literals)]
    lines.append("(allow file-read* %s)" % " ".join(reads))
    metas = refs("M", meta_literals)
    if metas:
        lines.append("(allow file-read-metadata %s)" % " ".join("(literal %s)" % r for r in metas))
    lines.append('(allow file-write-data (literal "/dev/null"))')
    return "\n".join(lines) + "\n", params


def child_env(root: str) -> Dict[str, str]:
    """Child env: a fresh minimal one (never inherits the caller's env -- it may hold keys). `HOME` / `TMPDIR` point at this run's root."""
    return {"PATH": "/usr/bin:/bin", "HOME": root, "TMPDIR": root}


_CHILD_SOURCE: Optional[str] = None


def child_source() -> str:
    global _CHILD_SOURCE
    if _CHILD_SOURCE is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sandbox_child.py"), encoding="utf-8") as fh:
            _CHILD_SOURCE = fh.read()
    return _CHILD_SOURCE


def argv_for(root: str, *, seatbelt: bool = True) -> Tuple[List[str], List[str]]:
    """-> `(argv, readable roots)`. `seatbelt=False` only lets tests verify the second layer alone."""
    exe, _home, execs = interpreter()
    roots = read_roots(root)
    py = [exe, "-I", "-S", "-B", "-u", "-X", "utf8", "-c", child_source()]
    if not seatbelt:
        return py, roots
    meta: List[str] = []
    for p in list(META_LITERALS) + roots + list(execs):
        for a in ancestors(p) + ([p] if p in META_LITERALS else []):
            if a not in meta:
                meta.append(a)
    text, params = profile(exec_paths=execs, read_subpaths=roots, read_literals=list(READ_LITERALS) + list(execs),
                           meta_literals=meta)
    cmd = [SANDBOX_EXEC]
    for k, v in params.items():
        cmd += ["-D", "%s=%s" % (k, v)]
    return cmd + ["-p", text] + py, roots


# ── Inputs ───────────────────────────────────────────────────────────────────────

InputValue = Union[str, bytes, "os.PathLike[str]"]


def normalize_inputs(inputs: Optional[Mapping[str, InputValue]]) -> Dict[str, bytes]:
    """`{relative path: str | bytes | PathLike}` -> `{relative path: bytes}` (str as UTF-8; PathLike = read that regular file).
    Bad names / unreadable files = ValueError (programming error)."""
    out: Dict[str, bytes] = {}
    for name, value in (inputs or {}).items():
        if not isinstance(name, str) or not name or "\0" in name or "\\" in name:
            raise ValueError("input name must be a non-empty relative path: %r" % (name,))
        pp = PurePosixPath(name)
        if pp.is_absolute() or any(part in ("", ".", "..") for part in name.split("/")):
            raise ValueError("input name must not be absolute or contain . / .. / empty segments: %r" % name)
        if isinstance(value, bytes):
            out[name] = value
        elif isinstance(value, str):
            out[name] = value.encode("utf-8")
        elif isinstance(value, os.PathLike):
            src = os.fspath(value)
            if not os.path.isfile(src):
                raise ValueError("input %r is not a regular file: %s" % (name, src))
            try:
                with open(src, "rb") as fh:
                    out[name] = fh.read()
            except OSError as e:
                raise ValueError("input %r cannot be read: %s" % (name, e)) from e
        else:
            raise ValueError("input %r must be str / bytes / PathLike (got %s)" % (name, type(value).__name__))
    return out


def _materialize(root: str, files: Mapping[str, bytes]) -> str:
    input_dir = os.path.join(root, INPUT_DIRNAME)
    os.makedirs(input_dir)
    for name, data in files.items():
        path = os.path.join(input_dir, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:   # written once before the child starts; no concurrent readers
            fh.write(data)
        os.chmod(path, 0o444)
    return input_dir


# ── Run ──────────────────────────────────────────────────────────────────────────

class _Output:
    """stdout + stderr combined bytes are capped: past the cap keep only the head and set `over` (the watchdog then KILLs)."""

    def __init__(self, cap: int):
        self.cap, self.total = cap, 0
        self.bufs = {"out": bytearray(), "err": bytearray()}
        self.lock = threading.Lock()
        self.over = threading.Event()

    def pump(self, fd: int, key: str) -> None:
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            with self.lock:
                room = self.cap - self.total
                if room > 0:
                    self.bufs[key] += chunk[:room]
                self.total += len(chunk)
                if self.total > self.cap:
                    self.over.set()

    def text(self, key: str) -> str:
        with self.lock:
            return bytes(self.bufs[key]).decode("utf-8", "replace")


def _read_all(fd: int, sink: bytearray) -> None:
    try:
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            room = RESULT_PIPE_MAX_BYTES - len(sink)
            if room > 0:
                sink += chunk[:room]
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_spec(stream, data: bytes) -> None:
    try:
        stream.write(data)
        stream.close()
    except OSError:          # the child exited without reading (sandbox failed to start)
        pass


def _records(raw: bytes) -> Tuple[bool, Optional[dict]]:
    started, done = False, None
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            started = started or bool(obj.get("started"))
            if obj.get("done"):
                done = obj
    return started, done


def classify(*, killed: str, started: bool, rc: Optional[int], done: Optional[dict], cpu_s: Optional[float],
             peak_bytes: Optional[int], limits: Limits) -> str:
    """One run -> one of `KINDS` (pure). Parent-side kills (cancel / output / memory / wall clock) take precedence; then the CPU-limit signal;
    then the post-hoc peak (the watchdog polls, so a spike that finishes between two samples is only visible via `wait4`'s peak RSS => over the cap still counts and the result is discarded);
    never sent started = sandbox could not start; never sent done = crashed; otherwise by the exception the bootstrap returned."""
    if killed:
        return _KILLED_KIND[killed]
    if rc == -signal.SIGXCPU or (rc == -signal.SIGKILL and cpu_s is not None and cpu_s >= limits.cpu_s):
        return KIND_CPU
    if peak_bytes is not None and peak_bytes > limits.mem_mb * _MB:
        return KIND_MEMORY
    if not started:
        return KIND_UNAVAILABLE
    if done is None:
        return KIND_CRASHED
    exc = done.get("exc_type")
    if not exc:
        return KIND_OK
    if done.get("phase") == "compile" and exc in ("SyntaxError", "IndentationError", "TabError"):
        return KIND_SYNTAX
    if done.get("denied_exc"):
        return KIND_DENIED
    if exc == "MemoryError":
        return KIND_MEMORY
    return KIND_EXCEPTION


def message(kind: str, limits: Limits, *, rc: Optional[int], done: Optional[dict], stderr: str,
            killed: str = "", peak_bytes: Optional[int] = None) -> str:
    """One clear error per kind (with an English marker)."""
    exc = "%s: %s" % ((done or {}).get("exc_type") or "", (done or {}).get("exc") or "")
    tail = (stderr or "").strip()[-600:]
    if kind == KIND_OK:
        return ""
    if kind == KIND_TIMEOUT:
        return "timeout: not finished within %gs wall clock, process killed (sandbox wall-clock limit)" % limits.wall_s
    if kind == KIND_CPU:
        return "CPU time exceeded: used the full %ds of CPU, process killed by the OS (sandbox cpu limit)" % limits.cpu_s
    if kind == KIND_MEMORY:
        if killed == "memory":
            return "memory exceeded: footprint over %d MB, process killed (sandbox memory limit)" % limits.mem_mb
        if peak_bytes is not None and peak_bytes > limits.mem_mb * _MB:
            return ("memory exceeded: peak about %d MB > limit %d MB (spiked and finished before the watchdog could kill it; result discarded) (sandbox memory limit)"
                    % (peak_bytes // _MB, limits.mem_mb))
        return "out of memory: the code itself raised MemoryError (sandbox memory limit)"
    if kind == KIND_OUTPUT:
        return "output exceeded: stdout + stderr over %d bytes, process killed, only the head kept (sandbox output limit)" % limits.output_bytes
    if kind == KIND_DENIED:
        if (done or {}).get("exc_type") == "SandboxDenied":       # the audit hook's message already says the sandbox denied it and why
            return str((done or {}).get("exc") or "")
        return "sandbox denied: %s" % exc
    if kind == KIND_SYNTAX:
        return "syntax error in code: %s" % exc
    if kind == KIND_EXCEPTION:
        return exc
    if kind == KIND_CRASHED:
        return "process exited without returning a result (rc=%s)%s" % (rc, (": " + tail) if tail else "")
    if kind == KIND_UNAVAILABLE:
        return "sandbox cannot start (will NOT fall back to running unisolated): %s" % (tail or "rc=%s" % rc)
    if kind == KIND_CANCELLED:
        return "cancelled by the caller, process killed"
    return kind


def _exitcode(status: int) -> int:
    return os.waitstatus_to_exitcode(status)


def _spawn(argv: List[str], *, root: str, input_dir: str, roots: List[str], code: str, limits: Limits,
           cancel: Optional[threading.Event], guard: bool) -> Outcome:
    r_fd, w_fd = os.pipe()
    t0 = time.monotonic()
    try:
        p = subprocess.Popen(argv, cwd=root, env=child_env(root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, pass_fds=(w_fd,), start_new_session=True)
    except OSError as e:
        os.close(r_fd)
        os.close(w_fd)
        return Outcome(KIND_UNAVAILABLE, error="sandbox cannot start (will NOT fall back to running unisolated): %s: %s" % (type(e).__name__, e))
    os.close(w_fd)
    spec = {"code": code, "cpu_s": limits.cpu_s, "result_fd": w_fd, "input_dir": input_dir, "read_roots": roots,
            "result_chars": limits.result_chars, "guard": guard}
    out = _Output(limits.output_bytes)
    raw = bytearray()
    threads = [threading.Thread(target=out.pump, args=(p.stdout.fileno(), "out"), daemon=True),
               threading.Thread(target=out.pump, args=(p.stderr.fileno(), "err"), daemon=True),
               threading.Thread(target=_read_all, args=(r_fd, raw), daemon=True),
               threading.Thread(target=_write_spec, args=(p.stdin, json.dumps(spec).encode("utf-8")), daemon=True)]
    for t in threads:
        t.start()
    killed, peak, t_kill = "", 0, 0.0
    status, usage = 0, None
    while True:
        try:
            pid, status, usage = os.wait4(p.pid, os.WNOHANG)
        except ChildProcessError:
            pid = p.pid
        if pid:
            break
        now = time.monotonic()
        if not killed:
            if cancel is not None and cancel.is_set():
                killed = "cancel"
            elif out.over.is_set():
                killed = "output"
            elif now - t0 >= limits.wall_s:
                killed = "wall"
            else:
                fp = footprint_bytes(p.pid)
                if fp is not None:
                    peak = max(peak, fp)
                    if fp > limits.mem_mb * _MB:
                        killed = "memory"
            if killed:
                proctree.killtree(p.pid, grace_s=0)
                t_kill = now
        elif now - t_kill > REAP_WAIT_S:
            proctree.killtree(p.pid, grace_s=0)
            t_kill = now
        time.sleep(POLL_S)
    p.returncode = rc = _exitcode(status)
    for t in threads:
        t.join(timeout=5)
    for s in (p.stdout, p.stderr):
        try:
            s.close()
        except OSError:
            pass
    started, done = _records(bytes(raw))
    cpu = (usage.ru_utime + usage.ru_stime) if usage is not None else None
    if usage is not None:
        peak = max(peak, int(usage.ru_maxrss) * _MAXRSS_UNIT)
    stderr = out.text("err")
    kind = classify(killed=killed, started=started, rc=rc, done=done, cpu_s=cpu, peak_bytes=peak or None,
                    limits=limits)
    return Outcome(kind, error=message(kind, limits, rc=rc, done=done, stderr=stderr, killed=killed,
                                       peak_bytes=peak or None), stdout=out.text("out"),
                   stderr=stderr, result=(done or {}).get("result"), exc_type=(done or {}).get("exc_type") or "",
                   traceback=(done or {}).get("traceback") or "", denied=list((done or {}).get("denied") or []),
                   rc=rc, wall_s=round(time.monotonic() - t0, 3), cpu_s=round(cpu, 3) if cpu is not None else None,
                   peak_mem_mb=round(peak / _MB, 1) if peak else None)


def _execute(code: str, inputs, limits: Limits, cancel: Optional[threading.Event], *, seatbelt: bool = True,
             guard: bool = True) -> Outcome:
    """Body of `run_python`. `seatbelt` / `guard` only let tests verify each layer alone (production enables both)."""
    if not isinstance(code, str):
        raise ValueError("code must be a str")
    if not isinstance(limits, Limits):
        raise ValueError("limits must be a sandbox.Limits")
    files = normalize_inputs(inputs)
    ok, why = available()
    if not ok:
        return Outcome(KIND_UNAVAILABLE, error="sandbox cannot start (will NOT fall back to running unisolated): %s" % why)
    if cancel is not None and cancel.is_set():
        return Outcome(KIND_CANCELLED, error=message(KIND_CANCELLED, limits, rc=None, done=None, stderr=""))
    root = os.path.realpath(tempfile.mkdtemp(prefix="local-llm-sbx-"))
    try:
        input_dir = _materialize(root, files)
        argv, roots = argv_for(root, seatbelt=seatbelt)
        return _spawn(argv, root=root, input_dir=input_dir, roots=roots, code=code, limits=limits, cancel=cancel,
                      guard=guard)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run_python(code: str, *, inputs: Optional[Mapping[str, InputValue]] = None, limits: Limits = LIMITS,
               cancel: Optional[threading.Event] = None) -> Outcome:
    """Run a piece of Python in the sandbox -> `Outcome` (never raises because of the code itself; bad arguments = ValueError). See the module docstring."""
    return _execute(code, inputs, limits, cancel)


# ── Tool for the model ───────────────────────────────────────────────────────────

#: Tool parameters (a single string; passes `toolloop.union_type_paths`).
PARAMETERS = {"type": "object", "properties": {"code": {
    "type": "string",
    "description": "Python 3 code to run (standard library only). Use print() for output; make the last line an expression and its value is returned as result."}},
    "required": ["code"]}
#: Max chars per section of the text returned to the model (total within `toolloop.TOOL_RESULT_MAX_CHARS`; stdout gets the rest).
MODEL_HEAD_CHARS = 800
MODEL_TRACE_CHARS = 1500
MODEL_STDERR_CHARS = 800


def describe(files: Mapping[str, bytes], limits: Limits) -> str:
    """Tool description (for the model): what it can and cannot do, limits, and this round's input files."""
    listing = ", ".join("%s/%s (%d bytes)" % (INPUT_DIRNAME, n, len(b)) for n, b in sorted(files.items())) or "(none this round)"
    return ("Runs a piece of Python 3 code in an isolated sandbox and returns stdout and the value of the last expression. Anything that must be exact -- counting, sums, date differences, table statistics -- "
            "should be computed in code, not in your head. Standard library only (csv / json / datetime / collections / statistics / decimal / re / sqlite3 …); "
            "no network, no subprocesses, no writing files (keep intermediate results in memory); only the input files under %s/ are readable (relative to the cwd, also available as the variable INPUT_DIR). "
            "Every call is a fresh process; variables from the previous call are not kept. "
            "Limits: wall clock %gs, CPU %ds, memory %d MB, output %d bytes; exceeding one kills the process and reports an error. Input files: %s."
            % (INPUT_DIRNAME, limits.wall_s, limits.cpu_s, limits.mem_mb, limits.output_bytes, listing))


def _clip_head(text: str, n: int) -> str:
    return text if len(text) <= n else text[:max(0, n - 40)] + "\n…[truncated, %d chars total]" % len(text)


def _clip_tail(text: str, n: int) -> str:
    return text if len(text) <= n else "…[head cut, %d chars total]\n" % len(text) + text[-max(0, n - 40):]


def for_model(out: Outcome) -> str:
    """`Outcome` -> tool-result text returned to the model (plain-text sections, total within `toolloop.TOOL_RESULT_MAX_CHARS`)."""
    budget = TL.TOOL_RESULT_MAX_CHARS
    parts = [_clip_head("ok" if out.ok else "error[%s]: %s" % (out.kind, out.error), MODEL_HEAD_CHARS)]
    if out.denied and out.ok:
        parts.append(_clip_head("note: the sandbox blocked %d access attempt(s) (%s)" % (
            len(out.denied), "; ".join("%s %s" % (d.get("what"), d.get("target")) for d in out.denied[:3])),
            MODEL_HEAD_CHARS))
    if out.result is not None:
        parts.append(_clip_head("result: " + out.result, budget // 4))
    if out.traceback:
        parts.append("traceback:\n" + _clip_tail(out.traceback, MODEL_TRACE_CHARS))
    if out.stderr and not out.traceback:
        parts.append("stderr:\n" + _clip_tail(out.stderr, MODEL_STDERR_CHARS))
    used = sum(len(p) + 1 for p in parts)
    if out.stdout:
        room = budget - used - len("stdout:\n") - 1
        parts.append("stdout:\n" + _clip_head(out.stdout, max(0, room)))
    elif out.ok and out.result is None:
        parts.append("(no output; print() what you want to see, or make it the last-line expression)")
    return "\n".join(parts)[:budget]


def python_tool(*, inputs: Optional[Mapping[str, InputValue]] = None, limits: Limits = LIMITS,
                cancel: Optional[threading.Event] = None, name: str = TOOL_NAME) -> TL.Tool:
    """Sandbox tool for `toolloop.run` (callers opt in per call by putting it in that call's tools list). Machine can't run the sandbox -> `SandboxUnavailable`
    (callers check `available()` first). Inputs are validated and read here (every call then sees the same copy)."""
    ok, why = available()
    if not ok:
        raise SandboxUnavailable(why)
    if not isinstance(limits, Limits):
        raise ValueError("limits must be a sandbox.Limits")
    files = normalize_inputs(inputs)

    def run_code(code: str) -> str:
        return for_model(run_python(code, inputs=files, limits=limits, cancel=cancel))
    return TL.Tool(name, describe(files, limits), PARAMETERS, run_code)


# ── Health check ─────────────────────────────────────────────────────────────────

def check() -> dict:
    """Local sandbox health check (`local-llm sandbox check`): try one violation per wall; each must be denied and classified correctly -> `{ok, why, probes[]}`.
    Every target is created by the check itself (a temp "secret" file, a loopback listener); it never touches real $HOME file contents."""
    import socket  # noqa: PLC0415
    ok, why = available()
    if not ok:
        return {"ok": False, "why": why, "probes": []}
    tmp = tempfile.mkdtemp(prefix="local-llm-sbx-check-")
    secret = os.path.join(tmp, "secret.txt")
    with open(secret, "w", encoding="utf-8") as fh:
        fh.write("not-for-the-sandbox")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.1)
    port = srv.getsockname()[1]
    small = Limits(wall_s=3.0, cpu_s=1, mem_mb=128, output_bytes=4000, result_chars=200)
    home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)       # the caller's real $HOME (user db is not queryable inside the sandbox)
    probes = [
        ("compute", "sum(range(10))", KIND_OK, True, LIMITS),
        ("read-outside", "open(%r).read()" % secret, KIND_DENIED, True, LIMITS),
        ("read-outside-kernel-only", "open(%r).read()" % secret, KIND_DENIED, False, LIMITS),
        ("list-home", "import os\nlen(os.listdir(%r))" % home, KIND_DENIED, True, LIMITS),
        ("list-home-kernel-only", "import os\nlen(os.listdir(%r))" % home, KIND_DENIED, False, LIMITS),
        ("network", "import socket\nsocket.create_connection(('127.0.0.1', %d), timeout=2)" % port, KIND_DENIED, True,
         LIMITS),
        ("network-kernel-only", "import socket\nsocket.create_connection(('127.0.0.1', %d), timeout=2)" % port,
         KIND_DENIED, False, LIMITS),
        ("subprocess", "import subprocess\nsubprocess.run(['/bin/echo', 'x'])", KIND_DENIED, True, LIMITS),
        ("write", "open('input/x.txt', 'w').write('x')", KIND_DENIED, True, LIMITS),
        ("timeout", "import time\ntime.sleep(30)", KIND_TIMEOUT, True, small),
        ("cpu", "while True:\n    pass", KIND_CPU, True, Limits(wall_s=10.0, cpu_s=1, mem_mb=128, output_bytes=4000,
                                                                 result_chars=200)),
        ("memory-held", "import time\nb = bytearray(512 * 1024 * 1024)\nfor i in range(0, len(b), 4096):\n    b[i] = 1\n"
         "time.sleep(30)", KIND_MEMORY, True, Limits(wall_s=20.0, cpu_s=5, mem_mb=128, output_bytes=4000,
                                                       result_chars=200)),
        ("memory-spike", "b = bytearray(512 * 1024 * 1024)\nfor i in range(0, len(b), 4096):\n    b[i] = 1", KIND_MEMORY,
         True, small),
        ("output", "while True:\n    print('x' * 1000)", KIND_OUTPUT, True, small),
    ]
    rows = []
    try:
        for name, code, want, guard, lim in probes:
            r = _execute(code, {}, lim, None, guard=guard)
            leaked = "not-for-the-sandbox" in (r.stdout + (r.result or "") + r.stderr + r.traceback)
            rows.append({"probe": name, "want": want, "got": r.kind, "ok": r.kind == want and not leaked,
                         "error": r.error[:300], "wall_s": r.wall_s})
        try:
            conn, _ = srv.accept()
            conn.close()
            rows.append({"probe": "network-listener-untouched", "want": "no-connection", "got": "connected", "ok": False,
                         "error": "the loopback listener received a connection from inside the sandbox", "wall_s": 0.0})
        except OSError:
            rows.append({"probe": "network-listener-untouched", "want": "no-connection", "got": "no-connection",
                         "ok": True, "error": "", "wall_s": 0.0})
    finally:
        srv.close()
        shutil.rmtree(tmp, ignore_errors=True)
    bad = [r["probe"] for r in rows if not r["ok"]]
    unavailable = [r for r in rows if r["got"] == KIND_UNAVAILABLE]
    return {"ok": not bad, "why": ("sandbox cannot start: %s" % unavailable[0]["error"]) if unavailable else
            ("these walls are not sealed / misclassified: %s" % ", ".join(bad) if bad else ""), "probes": rows,
            "unavailable": bool(unavailable)}
