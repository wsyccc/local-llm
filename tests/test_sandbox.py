# -*- coding: utf-8 -*-
"""`local_llm.agent.sandbox` -- run model-written Python inside an isolated sandbox. New module, no legacy tests.

- Violations (reading outside input / listing $HOME / network / subprocesses / writing files / ctypes) are all denied and the error says the sandbox denied it; each of the two layers (kernel rules, audit hook)
  blocks **on its own** (`_execute(seatbelt=…, guard=…)` is for tests only). Every target is created by the test itself (a "secret" in tmp,
  a loopback listener); it never reads real $HOME file contents (it only tries to list the directory and asserts the denial).
- Timeout / CPU / memory / output overflow: the process is reaped and the kind and error message are explicit.
- Replay cases: on 2026-11-01 a real Qwen (friday, Qwen3.8-27B-8bit, thinking off, background priority) **wrote its own code** for four counting questions; replayed verbatim through the tool loop;
  expected values written by hand (counted / computed manually).
The real sandbox only exists on macOS; other platforms only run the "refuse when unavailable, never fall back to running unisolated" cases.
"""
from __future__ import annotations

import json
import os
import pathlib
import pwd
import socket
import sys
import threading
import time

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm import cli  # noqa: E402
from local_llm.agent import sandbox as SB  # noqa: E402
from local_llm.agent import sandbox_child as SC  # noqa: E402
from local_llm.agent import toolloop as TL  # noqa: E402

MAC = sys.platform == "darwin"
needs_mac = pytest.mark.skipif(not MAC, reason="the real sandbox (sandbox-exec) only exists on macOS")
SECRET = "sk-" + "test-not-for-the-sandbox-0f3a"
#: Three configurations: production (both layers), kernel rules only, audit hook only.
LAYERS = [pytest.param(True, True, id="both"), pytest.param(True, False, id="kernel-only"),
          pytest.param(False, True, id="hook-only")]
QUICK = SB.Limits(wall_s=15.0, cpu_s=5, mem_mb=256, output_bytes=8000, result_chars=500)


def _run(code, *, inputs=None, limits=QUICK, seatbelt=True, guard=True, cancel=None):
    return SB._execute(code, inputs, limits, cancel, seatbelt=seatbelt, guard=guard)  # noqa: SLF001


def _everything(r) -> str:
    return r.stdout + r.stderr + (r.result or "") + r.traceback + r.error


# ── Violations ───────────────────────────────────────────────────────────────────

@needs_mac
@pytest.mark.parametrize("seatbelt,guard", LAYERS)
def test_reading_outside_the_input_dir_is_denied(tmp_path, seatbelt, guard):
    """Change that turns it red: kernel rules widen reads (e.g. allow all of /private/var or subpath "/") / audit hook does not check open against readable roots."""
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET, encoding="utf-8")
    r = _run("open(%r).read()" % str(secret), seatbelt=seatbelt, guard=guard)
    assert r.kind == "denied", r.to_dict()
    assert SECRET not in _everything(r)
    assert "sandbox denied" in r.error
    if guard:
        assert r.denied and r.denied[0]["what"] == "read"


@needs_mac
@pytest.mark.parametrize("seatbelt,guard", LAYERS)
def test_the_callers_home_cannot_be_listed(seatbelt, guard):
    """Change that turns it red: $HOME sneaks into the readable roots (beyond the Python install tree). Only tries listing the directory, never reads file contents."""
    home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    r = _run("import os\nlen(os.listdir(%r))" % home, seatbelt=seatbelt, guard=guard)
    assert r.kind == "denied", r.to_dict()
    assert r.result is None


@needs_mac
@pytest.mark.parametrize("seatbelt,guard", LAYERS)
def test_network_is_denied_and_the_listener_never_sees_a_connection(seatbelt, guard):
    """Change that turns it red: rules allow network* / audit hook does not block socket events. Loopback is not allowed either (no network at all inside the sandbox)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.3)
    try:
        port = srv.getsockname()[1]
        r = _run("import socket\ns = socket.create_connection(('127.0.0.1', %d), timeout=3)\ns.sendall(b'hi')" % port,
                 seatbelt=seatbelt, guard=guard)
        assert r.kind == "denied", r.to_dict()
        assert "sandbox denied" in r.error
        with pytest.raises(OSError):
            srv.accept()
    finally:
        srv.close()


@needs_mac
@pytest.mark.parametrize("seatbelt,guard", LAYERS)
@pytest.mark.parametrize("code", [
    "import subprocess\nsubprocess.run(['/bin/echo', 'x'])",
    "import os\nos.system('/bin/echo x')",
    "import os\nos.execv('/bin/echo', ['/bin/echo', 'x'])",
], ids=["subprocess", "system", "execv"])
def test_starting_processes_is_denied(code, seatbelt, guard):
    """Change that turns it red: rules allow process-fork / another process-exec / audit hook does not block process events.
    With kernel rules only, `os.system` does not raise, it just returns a non-zero status (fork denied) -- the criterion is that echo produced no output."""
    r = _run(code, seatbelt=seatbelt, guard=guard)
    assert "x\n" not in r.stdout
    if not guard and "os.system" in code:
        assert r.ok and r.result not in (None, "0"), r.to_dict()
    else:
        assert r.kind == "denied", r.to_dict()


@needs_mac
@pytest.mark.parametrize("seatbelt,guard", LAYERS)
def test_writes_are_denied_even_into_the_input_dir(tmp_path, seatbelt, guard):
    """Change that turns it red: rules allow file-write* to the root / audit hook ignores the open mode. A target file outside the sandbox must not appear either."""
    target = tmp_path / "planted.txt"
    for code in ("open('input/a.txt', 'w').write('x')", "open(%r, 'w').write('x')" % str(target),
                 "import os\nos.remove('input/a.txt')"):
        r = _run(code, inputs={"a.txt": "original"}, seatbelt=seatbelt, guard=guard)
        assert r.kind == "denied", (code, r.to_dict())
    assert not target.exists()


@needs_mac
def test_ctypes_is_refused():
    """Change that turns it red: audit hook does not block ctypes (it can poke memory directly, defeating the second layer)."""
    r = _run("import ctypes\nctypes.CDLL(None)")
    assert r.kind == "denied" and r.denied[0] == {"what": "module", "target": "ctypes"}


@needs_mac
def test_the_child_env_carries_none_of_the_callers_variables(monkeypatch):
    """Change that turns it red: the child inherits the caller's env (which may hold keys) / HOME points back at the real $HOME."""
    monkeypatch.setenv("LOCAL_LLM_TEST_API_KEY", SECRET)
    r = _run("import os\nsorted(os.environ.items())")
    assert r.ok, r.to_dict()
    assert SECRET not in r.result
    keys = [k for k, _ in eval(r.result)]  # noqa: S307 -- our own repr
    assert keys == ["HOME", "PATH", "TMPDIR"]
    assert pwd.getpwuid(os.getuid()).pw_dir not in r.result


# ── Resource limits ──────────────────────────────────────────────────────────────

@needs_mac
def test_wall_clock_limit_kills_and_says_so():
    """Change that turns it red: the watchdog ignores the wall clock / a timeout does not reap the process (would wait the full 30s) / the message does not say timeout."""
    t0 = time.monotonic()
    r = _run("import time\ntime.sleep(30)", limits=SB.Limits(wall_s=1.5, cpu_s=5, mem_mb=256, output_bytes=8000,
                                                             result_chars=500))
    assert r.kind == "timeout" and "timeout" in r.error and "wall-clock" in r.error
    assert time.monotonic() - t0 < 10


@needs_mac
def test_cpu_limit_kills_a_busy_loop():
    """Change that turns it red: the bootstrap does not set RLIMIT_CPU (only the wall clock remains, reaped at 15s) / SIGXCPU not classified as cpu_limit."""
    t0 = time.monotonic()
    r = _run("while True:\n    pass", limits=SB.Limits(wall_s=15.0, cpu_s=1, mem_mb=256, output_bytes=8000,
                                                         result_chars=500))
    assert r.kind == "cpu_limit" and "CPU" in r.error
    assert time.monotonic() - t0 < 10


@needs_mac
def test_memory_limit_kills_a_running_hog():
    """Change that turns it red: the parent does not read phys_footprint / reads it but does not kill (would wait for the 30s sleep or the wall clock)."""
    t0 = time.monotonic()
    code = "import time\nb = bytearray(512 * 1024 * 1024)\nfor i in range(0, len(b), 4096):\n    b[i] = 1\ntime.sleep(30)"
    r = _run(code, limits=SB.Limits(wall_s=20.0, cpu_s=10, mem_mb=128, output_bytes=8000, result_chars=500))
    assert r.kind == "memory_limit" and "128 MB" in r.error
    assert time.monotonic() - t0 < 10


def test_a_spike_that_finishes_between_two_samples_is_still_over_the_limit():
    """The watchdog polls (on macOS short sleeps get coalesced by timers, effectively 50-100ms per tick): a spike that finishes quickly is only visible via wait4's peak.
    Change that turns it red: `classify` ignores the post-hoc peak -- a run over the limit is returned as ok."""
    lim = SB.Limits(wall_s=5.0, cpu_s=5, mem_mb=128, output_bytes=8000, result_chars=500)
    done = {"done": True, "exc_type": None, "phase": "run"}
    assert SB.classify(killed="", started=True, rc=0, done=done, cpu_s=0.1, peak_bytes=600 * 1024 * 1024,
                       limits=lim) == "memory_limit"
    assert SB.classify(killed="", started=True, rc=0, done=done, cpu_s=0.1, peak_bytes=20 * 1024 * 1024,
                       limits=lim) == "ok"
    msg = SB.message("memory_limit", lim, rc=0, done=done, stderr="", peak_bytes=600 * 1024 * 1024)
    assert "600 MB" in msg and "128 MB" in msg and "discarded" in msg


@needs_mac
def test_output_limit_kills_and_keeps_only_the_head():
    """Change that turns it red: output is uncapped (endless print runs until the wall clock) / not killed when over / more than the cap is returned."""
    t0 = time.monotonic()
    r = _run("while True:\n    print('x' * 1000)", limits=SB.Limits(wall_s=15.0, cpu_s=10, mem_mb=256,
                                                                      output_bytes=4000, result_chars=500))
    assert r.kind == "output_limit" and "4000 bytes" in r.error
    assert 0 < len(r.stdout.encode("utf-8")) <= 4000
    assert time.monotonic() - t0 < 10


# ── Cancel / unavailable ─────────────────────────────────────────────────────────

@needs_mac
def test_cancel_before_start_starts_nothing(monkeypatch):
    """Change that turns it red: cancel is only checked inside wait loops -- the process starts even though it is already set (pitfall card cancel-flag-checked-only-in-wait-loops)."""
    started = []
    monkeypatch.setattr(SB.subprocess, "Popen", lambda *a, **k: started.append(a))
    ev = threading.Event()
    ev.set()
    r = SB.run_python("1 + 1", cancel=ev)
    assert r.kind == "cancelled" and started == []


@needs_mac
def test_cancel_while_running_kills_the_process():
    ev = threading.Event()
    threading.Timer(0.5, ev.set).start()
    t0 = time.monotonic()
    r = _run("import time\ntime.sleep(30)", cancel=ev)
    assert r.kind == "cancelled" and time.monotonic() - t0 < 10


def test_unsupported_platform_is_unavailable_and_never_runs_unsandboxed(monkeypatch):
    """Change that turns it red: on an unsupported platform it falls back to running unisolated / python_tool still builds an unusable tool."""
    started = []
    monkeypatch.setattr(SB.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(SB.sys, "platform", "linux")
    ok, why = SB.available()
    assert not ok and "macOS" in why
    r = SB.run_python("1 + 1")
    assert r.kind == "unavailable" and "will NOT fall back" in r.error and started == []
    with pytest.raises(SB.SandboxUnavailable):
        SB.python_tool()


@needs_mac
def test_a_python_installed_at_or_above_home_is_refused(monkeypatch):
    """The Python install tree is readable in full: if it lives in $HOME itself or an ancestor, $HOME becomes readable too => unavailable.
    Change that turns it red: `available` does not check how the install dir relates to $HOME."""
    exe = SB.interpreter()[0]
    for home in ("/", os.path.dirname(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)),
                 os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)):
        monkeypatch.setattr(SB, "interpreter", lambda h=home: (exe, h, [exe]))
        ok, why = SB.available()
        assert not ok and "$HOME" in why, home


@needs_mac
def test_a_sandbox_that_fails_to_apply_is_unavailable_not_a_code_error(tmp_path, monkeypatch):
    """Inside another sandbox sandbox-exec cannot start (`sandbox_apply: Operation not permitted`, rc 71): the child never sent started
    => `unavailable` (with the original text), NOT "code error", and certainly no fallback to running unisolated."""
    fake = tmp_path / "sandbox-exec"
    fake.write_text("#!/bin/sh\necho 'sandbox-exec: sandbox_apply: Operation not permitted' >&2\nexit 71\n")
    fake.chmod(0o755)
    monkeypatch.setattr(SB, "SANDBOX_EXEC", str(fake))
    r = SB.run_python("1 + 1")
    assert r.kind == "unavailable" and "sandbox_apply" in r.error and r.rc == 71


# ── Running the code itself ──────────────────────────────────────────────────────

@needs_mac
def test_last_expression_is_the_result_and_print_goes_to_stdout():
    r = SB.run_python("print('héllo')\nx = [3, 1, 2]\nsorted(x)")  # non-ASCII on purpose: UTF-8 stdout round trip
    assert r.ok and r.stdout == "héllo\n" and r.result == "[1, 2, 3]"
    r = SB.run_python("y = 41 + 1")
    assert r.ok and r.result is None and r.stdout == ""


@needs_mac
def test_errors_come_back_with_the_failing_line():
    r = SB.run_python("a = 1\nb = a / 0\n")
    assert r.kind == "exception" and r.exc_type == "ZeroDivisionError"
    assert 'File "<llm-code>", line 2' in r.traceback and "b = a / 0" in r.traceback
    r = SB.run_python("def f(:\n    pass")
    assert r.kind == "syntax_error" and "syntax error" in r.error
    r = SB.run_python("import sys\nsys.exit(3)")
    assert r.kind == "exception" and r.exc_type == "SystemExit"


@needs_mac
def test_timezones_and_the_common_stdlib_work_inside_the_sandbox():
    """Date questions need the tz database: `/usr/share/zoneinfo` is a symlink; without metadata for it (and its ancestors) in the rules, zoneinfo finds no time zone.
    Change that turns it red: `META_LITERALS` loses the time-zone entries / readable roots lose the tz database or the package-manager lib dir (`_decimal` links to mpdecimal)."""
    r = SB.run_python("import zoneinfo, datetime, decimal, statistics, sqlite3, hashlib\n"
                      "z = zoneinfo.ZoneInfo('Asia/Shanghai')\n"
                      "d = datetime.datetime(2026, 11, 1, 12, 0, tzinfo=datetime.timezone.utc).astimezone(z)\n"
                      "(d.hour, str(decimal.Decimal('0.1') + decimal.Decimal('0.2')), statistics.median([3, 1, 2]),\n"
                      " sqlite3.connect(':memory:').execute('select 6 * 7').fetchone()[0], hashlib.sha256(b'').hexdigest()[:8])")
    assert r.ok, r.to_dict()
    assert r.result == "(20, '0.3', 2, 42, 'e3b0c442')"


@needs_mac
def test_inputs_are_readable_under_input_and_from_input_dir(tmp_path):
    src = tmp_path / "orders.csv"
    src.write_bytes(b"id,amount\n1,2.5\n2,4\n")
    r = SB.run_python("import csv, os\nrows = list(csv.DictReader(open(os.path.join(INPUT_DIR, 'orders.csv'))))\n"
                      "print(open('input/notes/a.txt', encoding='utf-8').read())\nsum(float(x['amount']) for x in rows)",
                      inputs={"orders.csv": pathlib.Path(src), "notes/a.txt": "note"})
    assert r.ok, r.to_dict()
    assert r.result == "6.5" and r.stdout == "note\n"


def test_input_names_must_stay_inside_the_input_dir():
    for bad in ("../x", "/etc/passwd", "a//b", "", "./a", "a/../../b"):
        with pytest.raises(ValueError):
            SB.normalize_inputs({bad: "x"})
    with pytest.raises(ValueError):
        SB.normalize_inputs({"a.txt": 3})
    assert SB.normalize_inputs({"a.txt": "é", "b.bin": b"\x00"}) == {"a.txt": "é".encode("utf-8"), "b.bin": b"\x00"}


def test_limits_reject_nonsense():
    for kw in ({"wall_s": 0}, {"cpu_s": 1.5}, {"mem_mb": -1}, {"output_bytes": True}):
        args = {"wall_s": 1.0, "cpu_s": 1, "mem_mb": 64, "output_bytes": 100, "result_chars": 10}
        args.update(kw)
        with pytest.raises(ValueError):
            SB.Limits(**args)


# ── Rules / criteria (pure functions) ────────────────────────────────────────────

def test_profile_denies_by_default_and_has_no_network_or_paths_in_the_text():
    """Change that turns it red: rules are not deny-by-default / allow network / splice paths into the rule text (a quoted path would rewrite the rules)."""
    text, params = SB.profile(exec_paths=["/py/bin/python3"], read_subpaths=["/py", "/tmp/r \"x\""],
                              read_literals=["/"], meta_literals=["/py"])
    assert text.splitlines()[:2] == ["(version 1)", "(deny default)"]
    assert "network" not in text and "/py" not in text and "/tmp" not in text
    assert params == {"X0": "/py/bin/python3", "R0": "/py", "R1": "/tmp/r \"x\"", "L0": "/", "M0": "/py"}
    assert '(allow file-write-data (literal "/dev/null"))' in text
    assert "file-write*" not in text and "process-fork" not in text


def test_audit_verdicts():
    roots = ("/py", "/sbx/root")
    v = SC.verdict
    assert v("open", ("/sbx/root/input/a.csv", "r", 0), roots) is None
    assert v("open", ("/py/lib/python3.13/json/__init__.py", "rb", 0), roots) is None
    assert v("open", ("/etc/hosts", "r", 0), roots) == ("read", os.path.realpath("/etc/hosts"))
    assert v("open", ("/sbx/root/input/a.csv", "w", 0), roots)[0] == "write"
    assert v("open", ("/sbx/root/input/a.csv", None, os.O_WRONLY | os.O_CREAT), roots)[0] == "write"
    assert v("open", ("/dev/null", "w", 0), roots) is None
    assert v("open", (5, "r", 0), roots) is None
    assert v("socket.__new__", (None, 2, 1, 0), roots) == ("network", "socket.__new__")
    assert v("subprocess.Popen", ("/bin/ls", [], None, None), roots) == ("process", "subprocess.Popen")
    assert v("os.fork", (), roots) == ("process", "os.fork")
    assert v("import", ("ctypes", None, [], [], []), roots) == ("module", "ctypes")
    assert v("import", ("json", None, [], [], []), roots) is None
    assert v("sqlite3.connect", (":memory:",), roots) is None
    assert v("sqlite3.connect", ("/etc/x.db",), roots)[0] == "read"
    assert v("os.listdir", ("/etc",), roots)[0] == "read"
    assert v("os.remove", ("/sbx/root/input/a.csv",), roots) == ("write", "/sbx/root/input/a.csv")
    assert v("resource.setrlimit", (0, (1, 1)), roots) == ("rlimit", "resource.setrlimit")


# ── Tool for the model + replay cases ────────────────────────────────────────────

def test_tool_text_fits_the_tool_loop_cap_and_puts_the_error_first():
    """Change that turns it red: text returned to the model exceeds toolloop's truncation cap (cut in the middle, losing the error or result) / the error is not on the first line."""
    big = SB.Outcome("exception", error="ValueError: " + "e" * 5000, stdout="o" * 50000, stderr="s" * 9000,
                     result="r" * 9000, exc_type="ValueError", traceback="t" * 9000)
    text = SB.for_model(big)
    assert len(text) <= TL.TOOL_RESULT_MAX_CHARS
    assert text.startswith("error[exception]: ValueError: ")
    assert "\nresult: " in text and "\ntraceback:\n" in text and "\nstdout:\n" in text
    assert text.endswith("…[truncated, 50000 chars total]")           # stdout is cut to the remaining budget; the model knows there is more
    assert SB.for_model(SB.Outcome("ok", stdout="3\n")) == "ok\nstdout:\n3\n"


def test_tool_schema_is_a_single_string_and_lists_the_inputs(monkeypatch):
    monkeypatch.setattr(SB, "available", lambda: (True, ""))
    tool = SB.python_tool(inputs={"orders.csv": "a,b\n"})
    spec = tool.spec()["function"]
    assert spec["name"] == "run_python"
    assert spec["parameters"] == {"type": "object", "properties": {"code": {
        "type": "string", "description": spec["parameters"]["properties"]["code"]["description"]}},
        "required": ["code"]}
    assert TL.union_type_paths(spec["parameters"]) == []
    assert "input/orders.csv (4 bytes)" in spec["description"] and "no network" in spec["description"]


#: Code a real Qwen wrote for these four questions on 2026-11-01 (`codes`, verbatim) and the inputs. Expected values by hand: 12 occurrences of 的 counted manually;
#: October expenses total 1111.80 by hand (11 entries); 2026-02-14 -> 2026-11-01 = 260 days, 1990-07-23 -> 2026-11-01 = 36 years x 365 + 9 leap days
#: + 101 = 13250 days; 7 paid orders, total 1589.49 by hand.
#: The questions, inputs and model code stay in Chinese on purpose: this is a verbatim replay of a Chinese-language eval.
NOTE = ("我的朋友小李是一个很有趣的人。他的家在城市的东边,离我的公司不远。每到周末,他都会带着他的狗去公园散步,"
        "那里的空气很好,湖边的柳树也很美。上个月他买了一辆新的自行车,说是为了锻炼身体。其实我知道,他真正的目的,"
        "是想骑车去找他的女朋友。")
EXPENSES = ("2026-10-01 早餐 18.50\n2026-10-01 地铁 4.00\n2026-10-03 超市 128.40\n2026-10-05 电影 79.90\n"
            "2026-10-08 午餐 32.00\n2026-10-12 加油 315.75\n2026-10-15 书店 66.30\n2026-10-19 超市 207.15\n"
            "2026-10-22 理发 45.00\n2026-10-27 晚餐 156.80\n2026-10-31 话费 58.00\n")
ORDERS = ("order_id,customer,status,amount\nA1001,张三,paid,120.00\nA1002,李四,refunded,45.50\nA1003,钱五,paid,88.80\n"
          "A1004,吴六,pending,300.00\nA1005,张三,paid,15.20\nA1006,孙七,paid,999.99\nA1007,李四,cancelled,60.00\n"
          "A1008,周八,paid,42.10\nA1009,吴九,refunded,12.00\nA1010,郑十,paid,73.40\nA1011,张三,pending,18.00\n"
          "A1012,钱五,paid,250.00\n")
REPLAY = [
    pytest.param("input/note.txt 里这段话一共有多少个「的」字?", {"note.txt": NOTE}, [
        "text = open('input/note.txt', encoding='utf-8').read()\nprint(repr(text))\nprint('的 count:', text.count('的'))\n",
    ], ["的 count: 12\n"], id="count-chars"),
    pytest.param("input/expenses.txt 是我十月的流水(日期 用途 金额),十月一共花了多少钱?", {"expenses.txt": EXPENSES}, [
        "total = 0.0\nwith open('input/expenses.txt', encoding='utf-8') as f:\n    for line in f:\n        line = line.strip()\n"
        "        if not line:\n            continue\n        parts = line.split()\n        total += float(parts[-1])\n"
        "print(f\"总花费: {total:.2f}\")\n"
        "print(f\"条目数: {sum(1 for l in open('input/expenses.txt', encoding='utf-8') if l.strip())}\")\n",
    ], ["ok\nstdout:\n总花费: 1111.80\n条目数: 11\n"], id="sum"),
    pytest.param("从 2026-02-14 到 2026-11-01 一共多少天?我 1990-07-23 出生,到 2026-11-01 一共活了多少天?", {}, [
        "from datetime import date\nd1 = (date(2026,11,1) - date(2026,2,14)).days\n"
        "d2 = (date(2026,11,1) - date(1990,7,23)).days\nprint(d1, d2)\n",
    ], ["ok\nstdout:\n260 13250\n"], id="date-diff"),
    pytest.param("input/orders.csv 里状态是 paid 的订单有几单?这些订单金额合计多少?", {"orders.csv": ORDERS}, [
        "import csv\nfrom decimal import Decimal\n\nwith open('input/orders.csv', newline='', encoding='utf-8') as f:\n"
        "    rows = list(csv.DictReader(f))\n\nprint(\"列名:\", rows[0].keys() if rows else None)\n"
        "print(\"总行数:\", len(rows))\nprint(\"前3行:\", rows[:3])\n",
        "import csv\nfrom decimal import Decimal\n\nwith open('input/orders.csv', newline='', encoding='utf-8') as f:\n"
        "    rows = list(csv.DictReader(f))\n\npaid = [r for r in rows if r['status'].strip().lower() == 'paid']\n"
        "total = sum(Decimal(r['amount']) for r in paid)\n\nprint(\"paid 订单数:\", len(paid))\nprint(\"金额合计:\", total)\n",
    ], ["总行数: 12\n", "ok\nstdout:\npaid 订单数: 7\n金额合计: 1589.49\n"], id="table-count"),
]


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(*script):
        e = LS.FakeEngine(script)
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, e)
        made.append((s, e))
        return s, e
    yield make
    for s, e in made:
        s.close()
        e.close()


@needs_mac
@pytest.mark.parametrize("question,inputs,codes,want", REPLAY)
def test_counting_questions_replayed_through_the_tool_loop(stack, question, inputs, codes, want):
    """Replay: the engine first returns the code a real Qwen wrote (tool calls) per the script, then a final answer; asserts the tool result **computed by the sandbox and fed back to the model**.
    Change that turns it red: the sandbox cannot read inputs / stdlib pieces missing (csv, decimal, datetime) / text returned to the model loses stdout / result not fed back as role=tool."""
    script = [LS.ok_json("", finish="tool_calls", tool_calls=[{"id": "c%d" % i, "type": "function", "function": {
        "name": "run_python", "arguments": json.dumps({"code": c}, ensure_ascii=False)}}]) for i, c in enumerate(codes)]
    s, e = stack(*script, LS.ok_json("done"))
    out = TL.run(LS.Kit().client(s.base_url), [{"role": "user", "content": question}], [SB.python_tool(inputs=inputs)],
                 purpose="t.sandbox", max_tokens=400, budget_s=120, priority="interactive", max_steps=len(codes) + 1)
    assert out.result.ok and out.stop_reason == "complete" and out.steps == len(codes) + 1
    assert [c["ok"] for c in out.calls] == [True] * len(codes)
    tool_msgs = [m for m in e.seen[-1]["body"]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c%d" % i for i in range(len(codes))]
    for m, w in zip(tool_msgs, want):
        assert m["content"].startswith("ok\n") and w in m["content"], m["content"]


# ── Command line ─────────────────────────────────────────────────────────────────

@needs_mac
def test_cli_sandbox_run(tmp_path, capsys):
    f = tmp_path / "t.csv"
    f.write_text("id,status\n1,paid\n2,refunded\n3,paid\n", encoding="utf-8")
    rc = cli.main(["sandbox", "run", "--code", "import csv\nsum(r['status'] == 'paid' for r in csv.DictReader("
                   "open('input/t.csv')))", "--input", "t.csv=%s" % f, "--json"])
    j = json.loads(capsys.readouterr().out)
    assert rc == 0 and j["ok"] and j["result"] == "2"
    rc = cli.main(["sandbox", "run", "--code", "1/0"])
    assert rc == 1 and capsys.readouterr().out.startswith("error[exception]: ZeroDivisionError")
    assert cli.main(["sandbox", "run", "--code", "1", "--input", "no-equals-sign"]) == 2


def test_cli_sandbox_check_rc(monkeypatch, capsys):
    """rc: 0 all sealed; 1 a wall leaks; 3 cannot start. Change that turns it red: rc 0 despite a leaking wall."""
    monkeypatch.setattr(SB, "check", lambda: {"ok": False, "why": "these walls are not sealed: network", "unavailable": False,
                                              "probes": [{"probe": "network", "want": "denied", "got": "ok", "ok": False}]})
    assert cli.main(["sandbox", "check"]) == 1
    monkeypatch.setattr(SB, "check", lambda: {"ok": False, "why": "macOS only", "probes": []})
    assert cli.main(["sandbox", "check"]) == 3
    capsys.readouterr()


@needs_mac
def test_self_check_passes_on_this_machine():
    """Real run of `local-llm sandbox check`: every wall sealed and every limit classified correctly (this machine is a Mac like friday / the callers)."""
    res = SB.check()
    assert res["ok"], res
    assert [r["probe"] for r in res["probes"]] == [
        "compute", "read-outside", "read-outside-kernel-only", "list-home", "list-home-kernel-only", "network",
        "network-kernel-only", "subprocess", "write", "timeout", "cpu", "memory-held", "memory-spike", "output",
        "network-listener-untouched"]
