# -*- coding: utf-8 -*-
"""Bootstrap for the sandbox child process: `agent/sandbox.py` passes this file's **source** via `python -I -S -c` to the interpreter inside the sandbox.

This file does not import the package inside the sandbox (after `-S` site-packages is not on sys.path): standard library only, fully self-contained.
Tests / the parent may import it for the pure functions (`verdict` / `split_last_expr`); `main()` only runs when `__name__ == "__main__"` (`-c`).

Steps (all criteria live here):
1. Read a JSON spec from stdin (code, CPU seconds, readable roots, result-channel fd); after that stdin is at EOF (`input()` in model code gets EOFError).
2. Lower its own resource limits: CPU time (soft limit -> SIGXCPU, hard limit = soft + `CPU_HARD_EXTRA_S` -> SIGKILL), file size 0, core 0.
   A lowered hard limit cannot be raised again (non-root). Memory is not handled here: macOS refuses to lower RLIMIT_AS / RLIMIT_DATA, so the parent watches phys_footprint.
3. Install an audit hook (`sys.addaudithook`, cannot be removed; this is the second layer, the first is sandbox-exec's kernel rules): network, spawning processes / sending signals,
   reading files outside the readable roots, writing files, ctypes, changing resource limits -- raise `SandboxDenied` on the spot (a PermissionError subclass whose message says the sandbox denied it),
   recording one `{what, target}` row per denial (at most `MAX_DENIED` rows).
4. First send `{"started": true}` on the result channel (the parent uses it to tell "sandbox could not start" from "code failed"), then run the code: if the last statement is an expression it is evaluated separately
   and its `repr` returned (like the interactive interpreter); the rest goes through `exec`.
5. Send `{"done": true, ...}`, flush stdout / stderr, `os._exit(0)` (does not wait for non-daemon threads started by the model code).
"""
from __future__ import annotations

import ast
import json
import linecache
import os
import sys
import traceback

#: File name of the model code (what shows up in tracebacks; the source is registered in linecache so tracebacks show the failing line).
CODE_NAME = "<llm-code>"
#: How many seconds the CPU hard limit exceeds the soft limit (soft -> SIGXCPU; if the model code ignores SIGXCPU the hard limit SIGKILLs it).
CPU_HARD_EXTRA_S = 1
#: Max denials recorded.
MAX_DENIED = 20
#: Max chars of the returned traceback (keep the tail: the last frames and the exception itself).
TRACEBACK_MAX_CHARS = 4000

#: Network: socket creation / connect / name resolution / connection events of protocol libraries.
NET_EVENTS = frozenset({
    "socket.__new__", "socket.bind", "socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyname_ex", "socket.gethostbyaddr", "socket.getnameinfo", "socket.sendto", "socket.sendmsg",
    "urllib.Request", "http.client.connect", "http.client.send", "ftplib.connect", "smtplib.connect",
    "poplib.connect", "imaplib.open", "nntplib.connect", "telnetlib.Telnet.open", "webbrowser.open",
    "syslog.openlog", "syslog.syslog",
})
#: Spawning processes / replacing the process image / signalling other processes.
PROC_EVENTS = frozenset({
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty",
    "os.kill", "os.killpg", "pty.spawn", "os.startfile",
})
#: Filesystem modifications (the sandbox is read-only).
WRITE_EVENTS = frozenset({
    "os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.chmod", "os.chown", "os.chflags", "os.lchflags",
    "os.link", "os.symlink", "os.truncate", "os.utime", "os.mkfifo", "os.mknod", "os.setxattr", "os.removexattr",
    "shutil.rmtree", "shutil.copyfile", "shutil.copymode", "shutil.copystat", "shutil.move", "shutil.chown",
    "shutil.make_archive", "shutil.unpack_archive",
})
#: Read events carrying a path (path in args[0]).
READ_PATH_EVENTS = frozenset({"os.listdir", "os.scandir", "os.listxattr", "os.getxattr"})
#: Modules that may not be imported (ctypes can poke memory directly, which would defeat the second layer).
BLOCKED_MODULES = ("ctypes", "_ctypes")
#: Write targets that do not count as writes (they go to a black hole).
WRITE_OK = frozenset({"/dev/null"})
#: These device files are readable regardless of the readable roots.
READ_OK = frozenset({"/dev/null", "/dev/urandom", "/dev/random"})

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

#: Denial messages shown to the model (say clearly that the sandbox denied it and why).
REASONS = {
    "network": "there is no network inside the sandbox",
    "process": "the sandbox does not allow spawning processes / signalling other processes",
    "read": "inside the sandbox only the input files under input/ and the standard library are readable",
    "write": "the sandbox is read-only and cannot write files (keep intermediate results in memory: variables / io.StringIO / sqlite3 ':memory:')",
    "module": "ctypes is not allowed inside the sandbox",
    "rlimit": "changing resource limits is not allowed inside the sandbox",
}


class SandboxDenied(PermissionError):
    """An access denied by the audit hook (the parent classifies it as `denied` via `denied_exc`)."""


def _under(path: str, roots) -> bool:
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def _real(path) -> str:
    p = os.fsdecode(path)
    return os.path.realpath(p)


def _is_write(mode, flags) -> bool:
    if isinstance(mode, str) and any(c in mode for c in "wax+"):
        return True
    return isinstance(flags, int) and flags >= 0 and bool(flags & _WRITE_FLAGS)


def verdict(event: str, args: tuple, read_roots) -> "tuple | None":
    """audit event -> `None` (allow) or `(kind, target)` (deny). Pure (only realpaths the path). kind is in `REASONS`."""
    if event == "open":
        path = args[0] if args else None
        if path is None or isinstance(path, int):
            return None                                 # open by fd (already open)
        p = _real(path)
        if _is_write(args[1] if len(args) > 1 else None, args[2] if len(args) > 2 else None):
            return None if p in WRITE_OK else ("write", p)
        return None if (p in READ_OK or _under(p, read_roots)) else ("read", p)
    if event in READ_PATH_EVENTS:
        path = args[0] if args else None
        if isinstance(path, int):
            return None
        p = _real("." if path is None else path)
        return None if _under(p, read_roots) else ("read", p)
    if event == "sqlite3.connect":
        db = args[0] if args else ""
        if isinstance(db, (str, bytes, os.PathLike)):
            d = os.fsdecode(db)
            if d in ("", ":memory:"):
                return None
            if d.startswith("file:"):
                return ("read", d)
            p = _real(d)
            return None if _under(p, read_roots) else ("read", p)
        return None
    if event in NET_EVENTS or event.startswith("socket."):
        return ("network", event)
    if event in PROC_EVENTS:
        return ("process", event)
    if event in WRITE_EVENTS:
        target = args[0] if args else ""
        return ("write", os.fsdecode(target) if isinstance(target, (str, bytes)) else event)
    if event == "import":
        name = str(args[0]) if args else ""
        if any(name == m or name.startswith(m + ".") for m in BLOCKED_MODULES):
            return ("module", name)
        return None
    if event.startswith("ctypes."):
        return ("module", event)
    if event in ("resource.setrlimit", "resource.prlimit"):
        return ("rlimit", event)
    return None


def make_hook(read_roots, denied: list):
    roots = tuple(read_roots)

    def hook(event, args):
        v = verdict(event, args, roots)
        if v is None:
            return
        what, target = v
        if len(denied) < MAX_DENIED:
            denied.append({"what": what, "target": str(target)[:300]})
        raise SandboxDenied("sandbox denied (%s): %s -- %s" % (what, REASONS[what], target))
    return hook


def split_last_expr(tree: ast.Module):
    """Last statement is an expression -> `(module without it, ast.Expression)`; otherwise `(original module, None)`."""
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = tree.body.pop()
        return tree, ast.Expression(last.value)
    return tree, None


def _denial_in_chain(exc: BaseException) -> bool:
    """The exception (or its __cause__ / __context__ chain) contains a sandbox denial: raised by the audit hook, or an EPERM from the kernel rules."""
    seen, cur = 0, exc
    while cur is not None and seen < 8:
        if isinstance(cur, SandboxDenied) or (isinstance(cur, PermissionError) and getattr(cur, "errno", None) == 1):
            return True
        cur = cur.__cause__ or cur.__context__
        seen += 1
    return False


def run_code(code: str, input_dir: str, result_chars: int) -> dict:
    """Run the model's code in a clean namespace -> `{phase, result, exc_type, exc, traceback, denied_exc, exit_code}`."""
    out = {"phase": "compile", "result": None, "exc_type": None, "exc": "", "traceback": "", "denied_exc": False,
           "exit_code": None}
    linecache.cache[CODE_NAME] = (len(code), None, code.splitlines(True), CODE_NAME)
    ns = {"__name__": "__main__", "__builtins__": __builtins__, "INPUT_DIR": input_dir}
    try:
        tree, last = split_last_expr(ast.parse(code, CODE_NAME, "exec"))
        body = compile(tree, CODE_NAME, "exec")
        tail = compile(last, CODE_NAME, "eval") if last is not None else None
        out["phase"] = "run"
        exec(body, ns)  # noqa: S102 -- this is exactly what the sandbox exists to run
        if tail is not None:
            value = eval(tail, ns)  # noqa: S307
            if value is not None:
                r = repr(value)
                out["result"] = r if len(r) <= result_chars else r[:result_chars] + "…[truncated, %d chars total]" % len(r)
    except SystemExit as e:
        out["exit_code"] = e.code if isinstance(e.code, int) or e.code is None else str(e.code)
        if e.code not in (None, 0):                     # sys.exit(non-zero) = the code itself reports failure
            out.update(exc_type="SystemExit", exc="sys.exit(%r)" % (e.code,))
    except BaseException as e:  # noqa: BLE001 -- any exception from model code is returned for it to see
        tb = e.__traceback__.tb_next if e.__traceback__ is not None else None   # drop the bootstrap's own frame
        text = "".join(traceback.format_exception(type(e), e, tb))
        out.update(exc_type=type(e).__name__, exc=str(e)[:1000], denied_exc=_denial_in_chain(e),
                   traceback=text[-TRACEBACK_MAX_CHARS:])
    return out


def main() -> None:
    spec = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    fd = int(spec["result_fd"])

    def emit(obj: dict) -> None:
        os.write(fd, (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    import resource  # noqa: PLC0415
    cpu = int(spec["cpu_s"])
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + CPU_HARD_EXTRA_S))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    denied: list = []
    if spec.get("guard", True):
        sys.addaudithook(make_hook(spec["read_roots"], denied))
    emit({"started": True})
    res = run_code(spec["code"], spec["input_dir"], int(spec["result_chars"]))
    res.update(done=True, denied=denied)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 -- return the result even if the model code closed stdout
        pass
    try:
        emit(res)
    finally:
        os._exit(0)


if __name__ == "__main__":
    main()
