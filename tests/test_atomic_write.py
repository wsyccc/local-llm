# -*- coding: utf-8 -*-
"""Atomic writes: the teeth of `local_llm._internal.atomicio` + lint "files read by other processes must not be written directly" (criteria `devtools/lib/atomicwritelint.py`).

The bug: `open(path, "w")` truncates and then writes in chunks -- the proxy reads the key-hash cache on every request, and `serve keys set-hash` rotates without restarting the proxy;
at the instant of a direct write the proxy reads an empty file = a legitimate caller is rejected (the same measurement elsewhere: direct writes 36%~74% bad JSON reads, atomic writes 0).
Locks: (1) atomicio regressing to direct writes / dropping os.replace / not inheriting permissions / not raising on failure; (2) a named writer function regressing to direct writes;
(3) someone adding a new direct write of keys / hashes / pf bundles anywhere in the repo.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import threading

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "devtools", "lib"))
sys.path.insert(0, os.path.join(REPO, "src"))

import atomicwritelint as L  # noqa: E402
from local_llm._internal import atomicio as A  # noqa: E402

_BIG = json.dumps({"rows": ["torn-read probe payload padding" * 20 for _ in range(200)]})


def test_atomic_publish_is_never_partially_visible(tmp_path):
    """Concurrent reads + repeatedly rewriting the same path -> never a single partial read. A direct-write version under the same pressure reads empty / partial JSON."""
    target = str(tmp_path / "hot.json")
    A.write_text_atomic(target, _BIG)
    stop, bad, total = threading.Event(), [0], [0]

    def reader():
        while not stop.is_set():
            try:
                with open(target, encoding="utf-8") as fh:
                    json.load(fh)
            except ValueError:
                bad[0] += 1
            total[0] += 1

    ths = [threading.Thread(target=reader, daemon=True) for _ in range(3)]
    for t in ths:
        t.start()
    try:
        for i in range(300):
            A.write_text_atomic(target, _BIG.replace("padding", "pad%d" % i))
    finally:
        stop.set()
        for t in ths:
            t.join(timeout=10)
    assert total[0] > 50, "reader thread never ran; this lock itself is broken"
    assert bad[0] == 0, "atomic write was read half-written: %d/%d" % (bad[0], total[0])


def test_tmp_name_is_hidden_and_same_dir(tmp_path):
    tmp = A.tmp_name_for(str(tmp_path / "x.sha256"), pid=4242)
    assert os.path.dirname(tmp) == str(tmp_path) and os.path.basename(tmp).startswith(".")
    assert tmp.endswith(".tmp") and "4242" in tmp


def test_mode_is_inherited_and_failure_raises_without_leftovers(tmp_path):
    p = str(tmp_path / "caller.sha256")
    A.write_text_atomic(p, "a\n", mode=0o600)
    A.write_text_atomic(p, "b\n")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600, "original permissions not inherited = a silent permission downgrade"
    locked = tmp_path / "locked"
    locked.mkdir()
    q = str(locked / "x")
    A.write_text_atomic(q, "old")
    os.chmod(str(locked), 0o500)
    try:
        raised = False
        try:
            A.write_text_atomic(q, "new")
        except OSError:
            raised = True
        assert raised, "write failed but did not raise"
        assert [n for n in os.listdir(str(locked)) if n.endswith(".tmp")] == []
    finally:
        os.chmod(str(locked), 0o700)
    with open(q, encoding="utf-8") as fh:
        assert fh.read() == "old"


def test_repo_has_no_unatomic_write_to_shared_files():
    """★ Load-bearing: no direct writes inside the named functions + no direct writes matching the drop-off vocabulary anywhere in the repo."""
    bad = []
    for rel, src in L.iter_repo_sources(REPO):
        for f in L.guarded_findings(rel, src) + L.dropoff_findings(rel, src):
            bad.append("%s:%d %s() %s → %s" % (f.relpath, f.lineno, f.func, f.form, f.context[:120]))
    assert not bad, "a file read by other processes is written directly (use local_llm._internal.atomicio instead):\n" + "\n".join(sorted(set(bad)))


def test_guarded_functions_still_exist():
    """A function in the list renamed / deleted -> leg A silently stops working. The expected names are written out independently here, not taken from GUARDED."""
    want = {"src/local_llm/serve/keys.py": {"write_hash_file", "refresh_hash", "set_hash"},
            "src/local_llm/serve/pf.py": {"write_bundle"}}
    assert {k: set(v) for k, v in L.GUARDED.items()} == want
    srcs = dict(L.iter_repo_sources(REPO))
    for rel, names in want.items():
        for name in names:
            assert ("def %s(" % name) in srcs[rel], (rel, name)


def test_lint_has_teeth_on_planted_writes():
    """Name the Break: removing any direct-write form / back-tracking assignments / the escape-hatch reason threshold -> red."""
    src = ("import os, shutil\nfrom pathlib import Path\n\n"
           "def write_hash_file(path, h):\n    with open(path, 'w') as fh:\n        fh.write(h)\n\n"
           "def publish(key_dir, caller, h):\n    p = os.path.join(key_dir, caller + '.sha256')\n"
           "    with open(p, 'w') as fh:\n        fh.write(h)\n"
           "    Path(key_dir, 'x.sha256').write_text(h)\n"
           "    shutil.copy2('/tmp/a', os.path.join(key_dir, 'b.sha256'))\n"
           "    with open(os.path.join(key_dir, 'log'), 'a') as fh:\n        fh.write(h)\n"
           "    open(os.path.join(key_dir, 'z.sha256'), 'w')  # atomicio: ok(x)\n"
           "    open(os.path.join(key_dir, 'y.sha256'), 'w')  # atomicio: ok(temporary snapshot read only by this process)\n")
    guarded = L.guarded_findings("src/local_llm/serve/keys.py", src)
    assert [(f.func, f.form) for f in guarded] == [("write_hash_file", "open-w")]
    forms = sorted((f.lineno, f.form) for f in L.dropoff_findings("src/x.py", src))
    assert forms == [(10, "open-w"), (12, "write_text"), (13, "shutil-copy2"), (16, "open-w")], forms
    assert L.dropoff_findings("src/x.py", "def f(args):\n    open(args.out, 'w').write('x')\n") == []
