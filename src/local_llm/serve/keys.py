# -*- coding: utf-8 -*-
"""local_llm.serve.keys -- the keys the proxy holds: **hashes only** (callers) + the engine key in plaintext (used only by the local engine).

| What | File (all under the deployment config's `key_dir`, dir 700, files 600) | Who writes it |
|---|---|---|
| Engine key | `engine.key` (plaintext) | `ensure_engine_key` (created if absent when the proxy / engine starts; O_EXCL, only one concurrent creator wins) |
| Caller key hash | `<caller>.sha256` (64 hex chars; or JSON `{"sha256", "rev", "fetched_at"}` = a cache refreshed from elsewhere) | ① the caller computes the hash and hands it to ops, who run `serve keys set-hash` (this repo never sees plaintext); ② for callers with `hash_refresh_cmd` in the deployment config, the proxy runs that command periodically (`refresh_hash`) |
| First-time handoff file | `<caller>.key` (plaintext, written once) | `serve keys init` (callers with `handoff: true` in the deployment config); the caller deletes it after picking it up (health check reports PENDING until then) |
| Temporary probe callers | `<probe name>.sha256` | `temp_callers` (generated at run time, deleted afterwards) |

- The **plaintext source of truth for caller keys is not in this repo** (each caller manages its own, in its own secret store); ⛔ this repo has **no code path that prints a key**.
- The forwarding layer re-reads hashes by file mtime (rotating a key needs no proxy restart).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
from typing import Callable, Dict, Iterator, Optional, Sequence

from local_llm._internal import atomicio

ENGINE_FILE = "engine.key"
HASH_SUFFIX = ".sha256"
HANDOFF_SUFFIX = ".key"
#: Local probe lock (only one probe at a time; `temp_callers`).
PROBE_LOCK_FILE = "probe.lock"
#: Max run time for `hash_refresh_cmd` (seconds).
REFRESH_CMD_TIMEOUT_S = 60

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def sha256_hex(key: str) -> str:
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()


def new_key() -> str:
    return secrets.token_urlsafe(32)


def hash_file(d: str, caller: str) -> str:
    return os.path.join(d, caller + HASH_SUFFIX)


def handoff_file(d: str, caller: str) -> str:
    return os.path.join(d, caller + HANDOFF_SUFFIX)


def _ensure_dir(d: str) -> None:
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass


def _write_excl(path: str, text: str) -> bool:
    """Create only if the file does not exist (600), and **it appears with its full content**; exists -> False (no overwrite).
    Writes a temp file in the same dir, then `os.link`s it to the target (target exists -> FileExistsError): of concurrently starting proxies / engines only one wins, and the other always
    reads a complete key -- ⛔ do not revert to "O_EXCL an empty file, then write": a latecomer would read the empty file between the two steps and treat the engine key as missing."""
    tmp = atomicio.tmp_name_for(path)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def valid_hash(h: str) -> bool:
    return bool(_HEX64.match((h or "").strip().lower()))


def read_hash_file(path: str) -> str:
    """`*.sha256` -> 64 lowercase hex chars; unreadable / wrong shape -> "". The copy refreshed from elsewhere is JSON."""
    raw = _read(path)
    if raw.startswith("{"):
        try:
            raw = str(json.loads(raw).get("sha256") or "")
        except ValueError:
            return ""
    raw = raw.lower()
    return raw if valid_hash(raw) else ""


def write_hash_file(path: str, h: str, *, meta: Optional[dict] = None) -> None:
    if not valid_hash(h):
        raise ValueError("not a 64-hex-char sha256")
    _ensure_dir(os.path.dirname(path))
    body = json.dumps(dict(meta or {}, sha256=h.lower()), ensure_ascii=False) + "\n" if meta is not None else h.lower() + "\n"
    atomicio.write_text_atomic(path, body, mode=0o600)


# ── engine key ───────────────────────────────────────────────────────────────
def ensure_engine_key(d: str) -> str:
    """Read it if present; otherwise create it. Of concurrently starting engines / forwarders only one can create it (O_EXCL)."""
    p = os.path.join(d, ENGINE_FILE)
    got = _read(p)
    if got:
        return got
    _ensure_dir(d)
    _write_excl(p, new_key() + "\n")
    return _read(p)


def read_engine_key(d: str) -> str:
    return _read(os.path.join(d, ENGINE_FILE))


# ── refreshing hashes from elsewhere (deployment config `hash_refresh_cmd`) ──
def parse_refresh_output(stdout: str) -> dict:
    """stdout of `hash_refresh_cmd` -> `{"sha256", "rev"}` (pure function); wrong shape -> ValueError. ⛔ Hashes only; any output carrying `secret` is rejected."""
    try:
        obj = json.loads((stdout or "").strip() or "null")
    except ValueError:
        raise ValueError("output is not JSON") from None
    if not isinstance(obj, dict):
        raise ValueError("output must be a JSON object {\"sha256\": …}")
    if any(k in obj for k in ("secret", "key", "value")):
        raise ValueError("plaintext fields are not allowed in the output (sha256 only)")
    h = str(obj.get("sha256") or "").lower()
    if not valid_hash(h):
        raise ValueError("sha256 is not 64 hex chars")
    return {"sha256": h, "rev": obj.get("rev")}


def cmd_fetcher(argv: Sequence[str], *, timeout_s: float = REFRESH_CMD_TIMEOUT_S,
                run: Callable = subprocess.run) -> Callable[[], dict]:
    """Deployment config `hash_refresh_cmd` -> a function that fetches the hash once (raises RuntimeError on failure; the reason never contains plaintext)."""
    def fetch() -> dict:
        try:
            r = run(list(argv), capture_output=True, text=True, timeout=timeout_s, stdin=subprocess.DEVNULL,
                    encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError("cannot run %s: %s" % (argv[0], type(e).__name__)) from None
        if r.returncode != 0:
            tail = (r.stderr or "").strip().splitlines()[-1:] or [""]
            raise RuntimeError("%s rc=%s:%s" % (os.path.basename(argv[0]), r.returncode, tail[0][:200]))
        try:
            return parse_refresh_output(r.stdout)
        except ValueError as e:
            raise RuntimeError("bad output from %s: %s" % (os.path.basename(argv[0]), e)) from None
    return fetch


def refresh_hash(d: str, caller: str, fetch: Callable[[], dict]) -> Dict[str, object]:
    """Fetch this caller's key hash from elsewhere and update the local cache if it changed -> `{sha256, source: remote|cache|none, error}`. Never raises."""
    p = hash_file(d, caller)
    try:
        row = fetch()
        h = str((row or {}).get("sha256") or "").lower()
        if not valid_hash(h):
            raise RuntimeError("fetched value is not a valid hash")
    except Exception as e:  # noqa: BLE001
        cached = read_hash_file(p)
        return {"sha256": cached, "source": "cache" if cached else "none", "error": str(e)}
    if read_hash_file(p) != h:
        write_hash_file(p, h, meta={"rev": (row or {}).get("rev"), "fetched_at": int(time.time())})
    return {"sha256": h, "source": "remote", "error": ""}


# ── ops actions ──────────────────────────────────────────────────────────────
def set_hash(d: str, caller: str, h: str, *, deploy) -> str:
    """Rotation: accepts only the new key's hash (the caller computes `printf %s "$KEY" | shasum -a 256`), writes `<caller>.sha256`.
    Callers with `hash_refresh_cmd` in the deployment config are ⛔ refused (their source of truth is elsewhere; a manual write would be overwritten by the next refresh); probe callers are ⛔ refused."""
    c = deploy.callers.get(caller)
    if c is None or c.probe:
        raise ValueError("caller %r is not in the deployment config (or is a probe)" % caller)
    if c.hash_refresh_cmd:
        raise ValueError("%s's hash is refreshed from elsewhere by hash_refresh_cmd (rotate its key at its source of truth; the proxy will pick it up)" % caller)
    h = (h or "").strip().lower()
    if not valid_hash(h):
        raise ValueError("--sha256 must be 64 hex chars")
    write_hash_file(hash_file(d, caller), h)
    return h


def init(deploy) -> Dict[str, object]:
    """Fill in what is missing (idempotent; nothing existing is touched): engine key; first-time handoff for `handoff` callers; one refresh for `hash_refresh_cmd` callers. ⛔ Prints no key."""
    d = deploy.key_dir
    _ensure_dir(d)
    done: Dict[str, object] = {"key_dir": d, "created": [], "refreshed": [], "errors": []}
    if not read_engine_key(d):
        ensure_engine_key(d)
        done["created"].append(ENGINE_FILE)
    for name, c in deploy.callers.items():
        if c.probe:
            continue
        if c.hash_refresh_cmd:
            r = refresh_hash(d, name, cmd_fetcher(c.hash_refresh_cmd))
            (done["errors"] if r["error"] else done["refreshed"]).append(
                "%s:%s" % (name, r["error"]) if r["error"] else name)
        elif c.handoff and not read_hash_file(hash_file(d, name)):
            k = new_key()
            _write_excl(handoff_file(d, name), k + "\n")
            write_hash_file(hash_file(d, name), sha256_hex(k))
            done["created"] += [name + HANDOFF_SUFFIX, name + HASH_SUFFIX]
    return done


def status(deploy) -> Dict[str, object]:
    """Which local pieces exist (⛔ no values, does not run refresh commands)."""
    d = deploy.key_dir
    callers: Dict[str, dict] = {}
    for name, c in deploy.callers.items():
        if c.probe:
            continue
        p = hash_file(d, name)
        meta: dict = {}
        raw = _read(p)
        if raw.startswith("{"):
            try:
                meta = json.loads(raw)
            except ValueError:
                meta = {}
        callers[name] = {"hash": bool(read_hash_file(p)), "fetched_at": meta.get("fetched_at"),
                         "source": "refresh_cmd" if c.hash_refresh_cmd else "file",
                         "handoff_pending": os.path.exists(handoff_file(d, name))}
    out: Dict[str, object] = {"key_dir": d, "engine_key": bool(read_engine_key(d)), "callers": callers}
    try:
        out["dir_mode"] = oct(stat.S_IMODE(os.stat(d).st_mode))
    except OSError:
        out["dir_mode"] = None
    out["ok"] = bool(out["engine_key"] and all(v["hash"] for v in callers.values()))
    return out


def caller_hashes(d: str, callers: Sequence[str]) -> Dict[str, str]:
    """Callers known locally -> hash (reads files; missing ones are not listed)."""
    out = {}
    for c in callers:
        h = read_hash_file(hash_file(d, c))
        if h:
            out[c] = h
    return out


class ProbeBusy(RuntimeError):
    """Another probe is running (`temp_callers` could not get the local probe lock)."""


@contextlib.contextmanager
def temp_callers(deploy, callers: Sequence[str]) -> Iterator[Dict[str, str]]:
    """Temporary probe callers: take the local probe lock -> generate one random key per caller, write only its hash into the key dir -> yield `{caller: key}` (in memory only)
    -> delete the hash files on exit.
    - Lock: two probes share the temporary callers' hash files and would overwrite / delete each other's => only one at a time; lock unavailable -> `ProbeBusy`. flock is released by the kernel when the process dies.
    - Leftovers: holding the lock = no other probe is running => any temporary hashes already in the dir were left by a previous SIGKILL; delete them first.
    - SIGTERM: temporarily switched to raising SystemExit on the main thread so `finally` still deletes the files.
    ⛔ Only callers with `probe: true` in the deployment config; ⛔ prints no key."""
    probes = deploy.probe_callers()
    for c in callers:
        if c not in probes:
            raise ValueError("only probe callers can be used this way: %s" % ", ".join(probes))
    import fcntl  # noqa: PLC0415
    d = deploy.key_dir
    _ensure_dir(d)
    fd = os.open(os.path.join(d, PROBE_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ProbeBusy("another probe (isolation-probe / fairness-probe) is running; wait for it to finish") from None
        for c in probes:
            try:
                os.unlink(hash_file(d, c))
            except FileNotFoundError:
                pass
        prev = None
        if threading.current_thread() is threading.main_thread():
            def _term(_sig, _frm):
                raise SystemExit(128 + signal.SIGTERM)
            prev = signal.signal(signal.SIGTERM, _term)
        made: Dict[str, str] = {}
        try:
            for c in callers:
                k = new_key()
                write_hash_file(hash_file(d, c), sha256_hex(k))
                made[c] = k
            yield made
        finally:
            for c in callers:
                try:
                    os.unlink(hash_file(d, c))
                except FileNotFoundError:
                    pass
            if prev is not None:
                signal.signal(signal.SIGTERM, prev)
    finally:
        os.close(fd)

