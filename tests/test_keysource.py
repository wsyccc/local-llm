# -*- coding: utf-8 -*-
"""`local_llm.client.keysource` -- the caller supplies the key: a callback `fn(force)` or a file only its owner can read/write (`KeyFile`). New API.

The last two go through the **real proxy**: a key file with too-wide permissions sends no request at all; after key rotation the client gets 401 -> force re-reads the file and uses the new key.
"""
from __future__ import annotations

import os
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm.client import Client, KeyFile  # noqa: E402
from local_llm.client import keysource as KS  # noqa: E402
from local_llm.serve import proxy as P  # noqa: E402

SECRET = "sk-test-" + "s" * 32


def _keyfile(tmp_path, mode, text=SECRET + "\n", name="llm.key"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    os.chmod(p, mode)
    return str(p)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_owner_only_key_file_is_read(tmp_path, mode):
    assert KeyFile(_keyfile(tmp_path, mode))() == SECRET


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o606, 0o601])
def test_key_file_readable_by_group_or_others_is_refused(tmp_path, mode):
    """Goes red if: permissions not checked / only "others readable" checked, missing group / write bits missed. The refusal says how to fix it, ⛔ without the key."""
    path = _keyfile(tmp_path, mode)
    with pytest.raises(KeyError) as ei:
        KeyFile(path)()
    msg = str(ei.value)
    assert "chmod 600" in msg and path in msg and SECRET not in msg


@pytest.mark.parametrize("text", ["", "\n\n", "two words\n"])
def test_key_file_must_hold_exactly_one_key(tmp_path, text):
    with pytest.raises(KeyError):
        KeyFile(_keyfile(tmp_path, 0o600, text=text))()


def test_missing_key_file_is_a_key_error(tmp_path):
    with pytest.raises(KeyError):
        KeyFile(str(tmp_path / "nope.key"))()


def test_key_file_is_cached_until_forced_or_expired(tmp_path):
    """Goes red if: the disk is read on every request (slow, and a half-written file may be read during rotation) / force does not re-read (old key still used after 401) / ttl has no effect."""
    path = _keyfile(tmp_path, 0o600)
    kf = KeyFile(path)
    assert kf() == SECRET
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("rotated-key\n")
    assert kf() == SECRET and kf(force=True) == "rotated-key"
    short = KeyFile(path, ttl_s=0)
    assert short() == "rotated-key"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("rotated-again\n")
    assert short() == "rotated-again"


def test_key_file_repr_hides_the_key(tmp_path):
    kf = KeyFile(_keyfile(tmp_path, 0o600))
    kf()
    assert SECRET not in repr(kf) and "llm.key" in repr(kf)


def test_as_key_fn_normalises_every_way_of_giving_a_key(tmp_path):
    """Callbacks with force / without arguments / taking **kw, KeyFile, and path strings all normalize to `key_fn(force=False)`; anything else -> TypeError."""
    seen = []

    def with_force(force=False):
        seen.append(force)
        return "k1"

    def no_args():
        return "k2"

    def kwargs_only(**kw):
        seen.append(kw)
        return "k3"
    f = KS.as_key_fn(with_force)
    assert f() == "k1" and f(force=True) == "k1" and seen == [False, True]
    assert KS.as_key_fn(no_args)(force=True) == "k2"
    assert KS.as_key_fn(kwargs_only)(force=True) == "k3" and seen[-1] == {"force": True}
    kf = KeyFile(_keyfile(tmp_path, 0o600))
    assert KS.as_key_fn(kf) is kf
    from_path = KS.as_key_fn(_keyfile(tmp_path, 0o600, name="b.key"))
    assert isinstance(from_path, KeyFile) and from_path() == SECRET
    with pytest.raises(TypeError):
        KS.as_key_fn(12345)


# ── Via the real proxy ──
@pytest.fixture
def stack(tmp_path):
    e = LS.FakeEngine([LS.ok_json("ok")])
    home = tmp_path / "home"
    home.mkdir()
    s = LS.Stack(home, e)
    yield s, e
    s.close()
    e.close()


def test_too_open_key_file_sends_nothing(stack, tmp_path):
    s, e = stack
    path = _keyfile(tmp_path, 0o644, text=LS.WORK_KEY + "\n")
    r = Client(base_url=s.base_url, key=KeyFile(path), caller="work", sleep=lambda x: None).chat(
        LS.MSGS, purpose="t.key", max_tokens=10, budget_s=30, priority="interactive")
    assert not r.ok and r.failure == "no_key" and r.stop_reason == "rejected" and e.seen == []
    assert "chmod 600" in r.detail and LS.WORK_KEY not in r.detail


def test_rotated_key_file_is_reread_after_one_401(stack, tmp_path):
    """The server rotated the key and the caller wrote the new key into the same file: the client holds the old cached one -> proxy 401 -> force re-reads the file -> new key accepted.
    Goes red if: no force after 401 (KeyFile caches 600s, old key forever) / no retry after 401."""
    s, e = stack
    path = _keyfile(tmp_path, 0o600, text=LS.WORK_KEY + "\n")
    slept = []
    c = Client(base_url=s.base_url, key=KeyFile(path), caller="work", sleep=slept.append)
    assert c.chat(LS.MSGS, purpose="t.key", max_tokens=10, budget_s=30, priority="interactive").ok
    new_key = "work-key-two-" + "b" * 40
    s.settings.keyring = P.KeyRing.static({"work": new_key, "gideon": LS.GIDEON_KEY})
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new_key + "\n")
    r = c.chat(LS.MSGS, purpose="t.key", max_tokens=10, budget_s=30, priority="interactive")
    assert r.ok and r.text == "ok" and slept == [] and len(e.seen) == 2
    assert [a["status"] for a in r.attempts] == [401, 200]


def test_a_plaintext_looking_key_string_is_refused_without_echoing_it():
    """A string `key=` is only a file path; not path-like (no `/`, not starting with `~`) = most likely a plaintext key passed by mistake -> refused, and the exception does not contain the value.
    Break: still treated as a path (then "cannot read key file: <plaintext>" ends up in logs / tracebacks)."""
    secret = "sk-" + "Q" * 40
    with pytest.raises(ValueError) as ei:
        KS.as_key_fn(secret)
    assert secret not in str(ei.value)
    assert isinstance(KS.as_key_fn("~/x.key"), KeyFile)
    assert isinstance(KS.as_key_fn("/tmp/x.key"), KeyFile)
