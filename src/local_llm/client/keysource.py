# -*- coding: utf-8 -*-
"""local_llm.client.keysource -- where the caller's key comes from: **supplied by the caller** (a callback, or a mode-600 file).

⛔ The library never reads any secret store itself (each caller keeps its own secret-store access in its own adapter layer). Two ways to supply it:
- `KeyFile(path)`: one line of key in a file; **permissions must be owner-only read/write** (`mode & 0o077 == 0`, i.e. 600 / 400), otherwise refused (`KeyError`
  explaining the fix) -- a key lying in a file others can read must not be treated as normal;
- callback `fn(force: bool) -> str`: `force=True` = the server just answered 401 (the key may have just rotated), so bypass the caller's own cache and refetch.
Both are normalized by `as_key_fn` into `key_fn(force=False) -> str`; failure -> raises (the client maps it to `no_key`, ⛔ never prints the key).
"""
from __future__ import annotations

import os
import stat
import threading
import time
from typing import Callable, Union

KeyFn = Callable[..., str]


class KeyFile:
    """Read the key from a mode-600 file (cached in-process for `ttl_s` seconds; re-read on `force`)."""

    def __init__(self, path: str, *, ttl_s: float = 600.0):
        self.path = os.path.expanduser(path)
        self.ttl_s = float(ttl_s)
        self._lock = threading.Lock()
        self._value = ""
        self._at = 0.0

    def __call__(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._value and time.monotonic() - self._at < self.ttl_s:
                return self._value
            self._value = read_key_file(self.path)
            self._at = time.monotonic()
            return self._value

    def __repr__(self) -> str:  # ⛔ never includes the value
        return "KeyFile(%r)" % self.path


def read_key_file(path: str) -> str:
    """Read the key file -> key; missing / permissions too wide / empty -> `KeyError` (reason contains no key)."""
    try:
        st = os.stat(path)
    except OSError as e:
        raise KeyError("cannot read key file: %s (%s)" % (path, type(e).__name__)) from None
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise KeyError("key file %s has permissions %s that are too wide (group / others can read) -- chmod 600 %s" % (
            path, oct(stat.S_IMODE(st.st_mode)), path))
    with open(path, encoding="utf-8") as fh:
        v = fh.read().strip()
    if not v or any(ch.isspace() for ch in v):
        raise KeyError("key file %s is empty / not a single-line key" % path)
    return v


def looks_like_path(s: str) -> bool:
    """Does the string look like a file path (pure): contains `/` or starts with `~`. A plaintext key (token_urlsafe etc.) has no `/`."""
    return "/" in s or s.startswith("~")


def as_key_fn(key: Union[KeyFn, KeyFile, str]) -> KeyFn:
    """Whatever the caller gave -> `key_fn(force=False) -> str`. A string = a key file path (⛔ a plaintext key is not accepted as an argument: it would end up in logs / tracebacks)."""
    if isinstance(key, str):
        if not looks_like_path(key):
            # ⛔ never put this value into the exception / logs: it is quite possibly a plaintext key passed by mistake
            raise ValueError("a string key is only accepted as a key file path (must contain / or start with ~); pass a plaintext key via a callback fn(force)")
        return KeyFile(key)
    if not callable(key):
        raise TypeError("key must be a callback fn(force: bool) -> str or KeyFile(path)")
    if isinstance(key, KeyFile):
        return key

    import inspect  # noqa: PLC0415
    try:
        params = inspect.signature(key).parameters
        takes_force = "force" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        takes_force = True

    def fn(force: bool = False) -> str:
        return key(force=force) if takes_force else key()
    return fn
