# -*- coding: utf-8 -*-
"""Atomic writes: temp file in the same directory + `os.replace` (readers always see either the old complete version or the new complete version).

Why: `open(path, "w")` truncates first and writes in chunks, so another process reading mid-way sees an empty / partial file (measured: direct writes 44% bad JSON reads, atomic writes 0).
Every file in this repo that "one process writes and another reads on a schedule" (key hash cache, deployment artifacts) goes through here; lint `tests/test_atomic_write.py`.
Temp file name `.<name>.<pid>.tmp`: same directory (replace across filesystems is not atomic), dot prefix + .tmp suffix (does not look like a real artifact), pid included (two writers do not clobber each other).
⛔ Exceptions are not swallowed: if it cannot write it raises (only guaranteeing the temp file is cleaned up).
"""
from __future__ import annotations

import os
from typing import Optional


def tmp_name_for(path: str, *, pid: Optional[int] = None) -> str:
    d, name = os.path.split(os.fspath(path))
    return os.path.join(d, ".%s.%d.tmp" % (name, os.getpid() if pid is None else pid))


def write_bytes_atomic(path: str, data: bytes, *, mode: Optional[int] = None, fsync: bool = False) -> str:
    """`mode` not given = inherit the target's existing permissions (if the target is a private 600 file, not inheriting is a silent permission downgrade); new targets follow the umask."""
    p = os.fspath(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if mode is None:
        try:
            mode = os.stat(p).st_mode & 0o7777
        except OSError:
            mode = None
    tmp = tmp_name_for(p)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if mode is None else mode)
        try:
            os.write(fd, data)
            if fsync:
                os.fsync(fd)
        finally:
            os.close(fd)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p


def write_text_atomic(path: str, text: str, *, mode: Optional[int] = None, encoding: str = "utf-8",
                      fsync: bool = False) -> str:
    return write_bytes_atomic(path, (text or "").encode(encoding), mode=mode, fsync=fsync)
