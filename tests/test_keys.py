# -*- coding: utf-8 -*-
"""Keys held by the proxy (`serve/keys.py`) + `proxy.KeyRing`, which identifies callers by hash.

- callers store only hashes (`<key_dir>/<caller>.sha256`); callers whose source of truth lives elsewhere are refreshed via the deployment config's `hash_refresh_cmd` (`cmd_fetcher` /
  `refresh_hash`; ⛔ any output with plaintext fields is rejected; the cache is used when a refresh fails);
- rotation `set_hash` (⛔ refuses callers sourced elsewhere and probes); `init` / `status` (⛔ never shows any value);
- temporary probe callers (`temp_callers`: lock, leftover cleanup, deleted on SIGTERM too).
"Fake command" = a small Python script in tmp that prints a JSON file's content to stdout verbatim (tests edit that file to simulate a key rotation at the source). Expected values are hand-written.
"""
from __future__ import annotations

import json
import os
import signal
import stat
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import deploy_dict, make_deploy  # noqa: E402
from local_llm.serve import keys as K  # noqa: E402
from local_llm.serve import proxy as PX  # noqa: E402

PLAIN_G = "gideon-plain-" + "g" * 40
PLAIN_W = "work-plain-" + "w" * 40

#: Fake hash_refresh_cmd: argv[1] = a file containing {"stdout": …, "stderr": …, "rc": …}.
FAKE_CMD = """
import json, sys
spec = json.load(open(sys.argv[1], encoding="utf-8"))
sys.stdout.write(spec.get("stdout", ""))
sys.stderr.write(spec.get("stderr", ""))
sys.exit(int(spec.get("rc", 0)))
"""


def _fake_cmd(tmp_path, *, stdout="", stderr="", rc=0):
    """-> (argv, function that changes the output)."""
    script, spec = tmp_path / "fake_fetch.py", tmp_path / "fetch_spec.json"
    script.write_text(FAKE_CMD, encoding="utf-8")

    def set_out(stdout="", stderr="", rc=0):
        spec.write_text(json.dumps({"stdout": stdout, "stderr": stderr, "rc": rc}), encoding="utf-8")
    set_out(stdout, stderr, rc)
    return [sys.executable, "-I", str(script), str(spec)], set_out


def _hash_out(plain, rev=1, **extra):
    return json.dumps(dict({"sha256": K.sha256_hex(plain), "rev": rev}, **extra))


def _deploy_with_refresh(tmp_path, argv):
    callers = deploy_dict()["callers"]
    callers["work"] = dict(callers["work"], hash_refresh_cmd=argv)
    return make_deploy(tmp_path, callers=callers)


# ═══════════ basics ═══════════
def test_sha256_hex_by_hand():
    assert K.sha256_hex("abc") == "ba7816bf8f01cfea" "414140de5dae2223" "b00361a396177a9c" "b410ff61f20015ad"


def test_read_hash_file_accepts_plain_hex_or_the_json_cache(tmp_path):
    h = K.sha256_hex("x")
    p = tmp_path / "a.sha256"
    p.write_text(h.upper() + "\n", encoding="utf-8")
    assert K.read_hash_file(str(p)) == h
    p.write_text(json.dumps({"sha256": h, "rev": 3}), encoding="utf-8")
    assert K.read_hash_file(str(p)) == h
    for bad in ("nothex", "{broken", json.dumps({"sha256": "abc"})):
        p.write_text(bad, encoding="utf-8")
        assert K.read_hash_file(str(p)) == ""
    assert K.read_hash_file(str(tmp_path / "missing")) == ""


def test_write_hash_file_refuses_garbage_and_is_private(tmp_path):
    d = tmp_path / "k"
    with pytest.raises(ValueError):
        K.write_hash_file(str(d / "a.sha256"), "not-a-hash")
    K.write_hash_file(str(d / "a.sha256"), K.sha256_hex("x"))
    assert stat.S_IMODE(os.stat(d / "a.sha256").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


def test_engine_key_is_created_once_private_and_then_reused(tmp_path):
    d = str(tmp_path / "k")
    k1 = K.ensure_engine_key(d)
    assert len(k1) >= 40 and K.read_engine_key(d) == k1
    assert K.ensure_engine_key(d) == k1                                # read if present, ⛔ never recreated
    assert stat.S_IMODE(os.stat(os.path.join(d, "engine.key")).st_mode) == 0o600


# ═══════════ hash_refresh_cmd:cmd_fetcher / refresh_hash ═══════════
def test_cmd_fetcher_reads_sha256_and_rev_from_a_real_command(tmp_path):
    """Name the Break: uppercase rejected / not normalized to lowercase (won't match a locally computed hash) / rev dropped -> red."""
    argv, _ = _fake_cmd(tmp_path, stdout=json.dumps({"sha256": "AB" * 32, "rev": 7}))
    assert K.cmd_fetcher(argv)() == {"sha256": "ab" * 32, "rev": 7}


@pytest.mark.parametrize("field", ["secret", "key", "value"])
def test_cmd_fetcher_refuses_output_that_carries_a_plaintext_field(tmp_path, field):
    """⛔ Hashes only. Name the Break: letting output with `secret` through -> plaintext enters the proxy process (then logs / errors) -> red;
    the value leaking into the error message -> red."""
    argv, _ = _fake_cmd(tmp_path, stdout=_hash_out(PLAIN_W, **{field: "PLAINTEXT-zz9"}))
    with pytest.raises(RuntimeError) as ei:
        K.cmd_fetcher(argv)()
    assert "PLAINTEXT-zz9" not in str(ei.value) and "plaintext" in str(ei.value)


@pytest.mark.parametrize("stdout, rc, stderr, word", [
    ("", 3, "boom: store unreachable\n", "rc=3"),
    ("not json", 0, "", "not JSON"),
    ('["x"]', 0, "", "JSON object"),
    (json.dumps({"sha256": "abc"}), 0, "", "64 hex"),
])
def test_cmd_fetcher_failures_are_runtime_errors_with_a_reason(tmp_path, stdout, rc, stderr, word):
    argv, _ = _fake_cmd(tmp_path, stdout=stdout, rc=rc, stderr=stderr)
    with pytest.raises(RuntimeError, match=word):
        K.cmd_fetcher(argv)()


def test_cmd_fetcher_reports_a_command_that_cannot_start(tmp_path):
    with pytest.raises(RuntimeError, match="cannot run"):
        K.cmd_fetcher([str(tmp_path / "no-such-binary")])()


def test_refresh_hash_writes_a_private_json_cache_and_only_rewrites_on_change(tmp_path):
    """Name the Break: rewriting even when the same hash comes back (rev / fetched_at change) -> red; cache not 600 -> red."""
    d = str(tmp_path / "k")
    h = "c0" * 32
    r = K.refresh_hash(d, "work", lambda: {"sha256": "C0" * 32, "rev": 1})
    assert r == {"sha256": "c0" * 32, "source": "remote", "error": ""}
    p = K.hash_file(d, "work")
    cache = json.load(open(p, encoding="utf-8"))
    assert (cache["sha256"], cache["rev"]) == (h, 1) and isinstance(cache["fetched_at"], int)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    K.refresh_hash(d, "work", lambda: {"sha256": h, "rev": 2})          # same hash -> file untouched
    assert json.load(open(p, encoding="utf-8"))["rev"] == 1
    K.refresh_hash(d, "work", lambda: {"sha256": "d1" * 32, "rev": 3})
    assert json.load(open(p, encoding="utf-8"))["sha256"] == "d1" * 32


def test_refresh_hash_falls_back_to_the_cache_and_never_raises(tmp_path):
    """Name the Break: dropping the cache when the source is down (service goes down with it) / raising (refresh thread dies) -> red."""
    d = str(tmp_path / "k")

    def down():
        raise RuntimeError("store unreachable")
    assert K.refresh_hash(d, "work", down) == {"sha256": "", "source": "none", "error": "store unreachable"}
    K.refresh_hash(d, "work", lambda: {"sha256": "e2" * 32})
    assert K.refresh_hash(d, "work", down) == {"sha256": "e2" * 32, "source": "cache", "error": "store unreachable"}
    got = K.refresh_hash(d, "work", lambda: {"sha256": "short"})
    assert got["source"] == "cache" and got["sha256"] == "e2" * 32 and got["error"]


# ═══════════ KeyRing ═══════════
def test_keyring_refreshes_on_a_miss_but_rate_limited_and_survives_an_outage(tmp_path):
    """Name the Break: not refreshing on an unknown key -> a key rotated at the source takes 10 minutes to be recognized; no rate limit -> every garbage key hits the source;
    dropping the cache when the source is down -> service down."""
    d = str(tmp_path / "keys")
    state = {"key": "old-work-" + "o" * 30, "calls": 0, "down": False}

    def fetch():
        state["calls"] += 1
        if state["down"]:
            raise RuntimeError("unreachable")
        return {"sha256": K.sha256_hex(state["key"]), "rev": 1}
    ring = PX.KeyRing(d, callers=("work", "gideon"), refreshers={"work": fetch})
    ring.refresh()
    assert ring.caller_for(state["key"]) == "work" and state["calls"] == 1
    state["key"] = "rotated-work-" + "r" * 30                        # rotated at the source
    assert ring.caller_for(state["key"]) == "work" and state["calls"] == 2
    assert ring.caller_for("garbage-" + "z" * 30) == "" and state["calls"] == 2   # rate limit: no new source call within 60s
    state["down"] = True
    ring.refresh()
    assert state["calls"] == 3
    assert ring.caller_for(state["key"]) == "work"                   # source down, still recognized (local cache)


def test_keyring_for_deploy_refreshes_through_the_deploys_hash_refresh_cmd(tmp_path):
    """Callers with `hash_refresh_cmd` in the deployment config: the proxy runs that command to refresh the cache. Name the Break: for_deploy ignores refreshers /
    probe callers counted as ready -> red."""
    argv, set_out = _fake_cmd(tmp_path, stdout=_hash_out(PLAIN_W, rev=1))
    dep = _deploy_with_refresh(tmp_path, argv)
    ring = PX.KeyRing.for_deploy(dep)
    assert ring.ready() == {"work": False, "gideon": False}
    assert ring.caller_for(PLAIN_W) == "work"                          # unknown -> refresh once on the spot -> recognized
    assert ring.ready() == {"work": True, "gideon": False}
    set_out(stdout=_hash_out("rotated-" + PLAIN_W, rev=2))
    res = ring.refresh(why="test")
    assert res["work"]["source"] == "remote" and ring.caller_for("rotated-" + PLAIN_W) == "work"
    assert ring.caller_for(PLAIN_W) == ""                              # the old key is no longer recognized
    set_out(stdout=_hash_out("x", secret="PLAIN"))                      # source emitted a plaintext field -> rejected, cache used
    res = ring.refresh(why="test")
    assert res["work"]["source"] == "cache" and ring.caller_for("rotated-" + PLAIN_W) == "work"


def test_set_hash_rotates_a_file_caller_and_the_proxy_sees_it_without_restart(tmp_path):
    """Name the Break: accepting a caller sourced elsewhere (work has hash_refresh_cmd: a manual write would be overwritten by the next refresh) / accepting a probe /
    accepting a malformed hash / plaintext written to disk / the proxy needing a restart to recognize it -> red."""
    argv, _ = _fake_cmd(tmp_path, stdout="", rc=1)
    dep = _deploy_with_refresh(tmp_path, argv)
    ring = PX.KeyRing.for_deploy(dep)
    newk = "abc"                                                       # sha256("abc") is a public standard test vector
    assert ring.caller_for(newk) == ""
    for caller, h in (("work", "a" * 64), ("isolation-probe", "a" * 64), ("stranger", "a" * 64),
                      ("gideon", "not-a-hash")):
        with pytest.raises(ValueError):
            K.set_hash(dep.key_dir, caller, h, deploy=dep)
    assert K.set_hash(dep.key_dir, "gideon", "BA7816BF8F01CFEA" "414140DE5DAE2223" "B00361A396177A9C" "B410FF61F20015AD",
                      deploy=dep) == "ba7816bf8f01cfea" "414140de5dae2223" "b00361a396177a9c" "b410ff61f20015ad"
    assert ring.caller_for(newk) == "gideon"
    p = os.path.join(str(tmp_path), "keys", "gideon.sha256")
    assert open(p, encoding="utf-8").read() == "ba7816bf8f01cfea" "414140de5dae2223" "b00361a396177a9c" "b410ff61f20015ad\n"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_keyring_sees_the_temporary_probe_caller_but_ready_ignores_probes(tmp_path):
    dep = make_deploy(tmp_path)
    ring = PX.KeyRing.for_deploy(dep)
    k = "probe-bg-key-" + "p" * 40
    assert ring.caller_for(k) == ""
    K.write_hash_file(K.hash_file(dep.key_dir, "probe-bg"), K.sha256_hex(k))
    assert ring.caller_for(k) == "probe-bg"
    assert set(ring.ready()) == {"work", "gideon"}


def test_keyring_static_never_touches_files_or_commands():
    ring = PX.KeyRing.static({"work": PLAIN_W})
    assert ring.caller_for(PLAIN_W) == "work" and ring.caller_for("x") == ""
    assert ring.refresh() == {} and ring.ready() == {"work": True}


# ═══════════ init / status ═══════════
def test_init_creates_the_engine_key_and_the_handoff_once_and_is_idempotent(tmp_path):
    """Name the Break: handoff plaintext and hash disagree / a rerun overwrites an existing key / file not 600 /
    files created for probes too -> red."""
    argv, _ = _fake_cmd(tmp_path, stdout=_hash_out(PLAIN_W))
    dep = _deploy_with_refresh(tmp_path, argv)
    done = K.init(dep)
    assert done["errors"] == [] and done["refreshed"] == ["work"]
    assert done["created"] == ["engine.key", "gideon.key", "gideon.sha256"]
    d = dep.key_dir
    handed = open(K.handoff_file(d, "gideon"), encoding="utf-8").read().strip()
    assert K.read_hash_file(K.hash_file(d, "gideon")) == K.sha256_hex(handed)
    assert K.read_hash_file(K.hash_file(d, "work")) == K.sha256_hex(PLAIN_W)
    assert sorted(os.listdir(d)) == ["engine.key", "gideon.key", "gideon.sha256", "work.sha256"]
    for f in os.listdir(d):
        assert stat.S_IMODE(os.stat(os.path.join(d, f)).st_mode) == 0o600, f
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    engine_key = K.read_engine_key(d)
    again = K.init(dep)
    assert again["created"] == [] and again["refreshed"] == ["work"]
    assert K.read_engine_key(d) == engine_key
    assert open(K.handoff_file(d, "gideon"), encoding="utf-8").read().strip() == handed


def test_init_reports_a_failing_refresh_and_leaves_status_not_ok(tmp_path):
    argv, _ = _fake_cmd(tmp_path, stdout="", stderr="store down\n", rc=2)
    dep = _deploy_with_refresh(tmp_path, argv)
    done = K.init(dep)
    assert len(done["errors"]) == 1 and done["errors"][0].startswith("work:") and "rc=2" in done["errors"][0]
    st = K.status(dep)
    assert st["ok"] is False and st["callers"]["work"]["hash"] is False


def test_status_reports_presence_only_and_skips_probes(tmp_path):
    """⛔ No values. Name the Break: status includes the engine key / hashes -> red; probes reported missing as if real callers -> red."""
    argv, _ = _fake_cmd(tmp_path, stdout=_hash_out(PLAIN_W))
    dep = _deploy_with_refresh(tmp_path, argv)
    K.init(dep)
    st = K.status(dep)
    text = json.dumps(st)
    assert K.read_engine_key(dep.key_dir) not in text and K.sha256_hex(PLAIN_W) not in text
    assert set(st["callers"]) == {"work", "gideon"}
    assert st["callers"]["work"]["source"] == "refresh_cmd" and st["callers"]["gideon"]["source"] == "file"
    assert isinstance(st["callers"]["work"]["fetched_at"], int) and st["callers"]["gideon"]["fetched_at"] is None
    assert st["callers"]["gideon"]["handoff_pending"] is True and st["callers"]["work"]["handoff_pending"] is False
    assert (st["ok"], st["engine_key"], st["dir_mode"]) == (True, True, "0o700")
    os.unlink(K.handoff_file(dep.key_dir, "gideon"))                   # the caller picked it up and deleted it
    assert K.status(dep)["callers"]["gideon"]["handoff_pending"] is False


# ═══════════ temporary probe callers ═══════════
def test_probe_callers_hold_a_lock_clean_up_stale_hashes_and_survive_sigterm(tmp_path):
    """isolation-probe and fairness-probe share the temporary callers' hash files.
    Name the Break: no lock (two probes running at once overwrite / delete each other) / hashes left by a previous SIGKILL not cleaned / not deleted on SIGTERM exit -> red."""
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("the SIGTERM handler is only installed on the main thread (this part needs the main thread)")
    dep = make_deploy(tmp_path)
    kd = dep.key_dir
    probes = ["isolation-probe", "probe-bg"]
    K.write_hash_file(K.hash_file(kd, "probe-bg"), K.sha256_hex("leftover-from-a-killed-run-" + "x" * 20))
    with K.temp_callers(dep, ["isolation-probe"]) as made:
        assert set(made) == {"isolation-probe"}
        assert K.caller_hashes(kd, probes) == {"isolation-probe": K.sha256_hex(made["isolation-probe"])}  # leftovers cleaned
        with pytest.raises(K.ProbeBusy):
            with K.temp_callers(dep, ["probe-bg"]):
                pass
        assert "isolation-probe" in K.caller_hashes(kd, probes)        # the rejected one did not touch the other's files
    assert K.caller_hashes(kd, probes) == {}
    with pytest.raises(SystemExit):
        with K.temp_callers(dep, probes):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)                                                # the signal arrives, so this never sleeps the full time
    assert K.caller_hashes(kd, probes) == {}
    with pytest.raises(ValueError):
        with K.temp_callers(dep, ["gideon"]):
            pass


def test_engine_key_is_never_visible_half_written(tmp_path, monkeypatch):
    """`_write_excl` writes a temp file and then links it: the target appears with full content. Break: reverting to "O_EXCL an empty file, then write" --
    a reader between the two steps (another proxy / engine just starting) reads an empty key. This injects a read right after "target created, content not yet written" to catch it."""
    seen = []
    real_open = os.open

    def spy_open(path, flags, mode=0o777, **kw):
        fd = real_open(path, flags, mode, **kw)
        target = os.path.join(str(tmp_path), K.ENGINE_FILE)
        if os.path.exists(target):
            with open(target, encoding="utf-8") as fh:
                seen.append(fh.read())
        return fd
    monkeypatch.setattr(K.os, "open", spy_open)
    got = K.ensure_engine_key(str(tmp_path))
    monkeypatch.undo()
    assert got and all(s.strip() == got for s in seen), seen
    assert stat.S_IMODE(os.stat(os.path.join(str(tmp_path), K.ENGINE_FILE)).st_mode) == 0o600
    assert not [n for n in os.listdir(str(tmp_path)) if n.endswith(".tmp")], "temp files must be cleaned up"
