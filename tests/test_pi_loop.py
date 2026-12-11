# -*- coding: utf-8 -*-
"""Device-tier Pi tool loop (`local_llm.agent.pi.loop` + criteria `guard`; replaces Gideon's qwen_tools.run_loop).

One group of tests per Gideon hard requirement (names carry req1-req5): 1) pinned version (frozen interface + extension shipped with the package) 2) whitelist passed every call 3) cwd + add_dirs directory sandbox
4) per-call / total output limits 5) model unavailable = explicit error; never a made-up / empty answer.
Three layers: the pure criteria (`guard`) are tested directly; `loop.run` wiring and failure classification use a "fake Pi" (a Python script that, like the extension, asks the guard first and then the model via the relay)
through a real relay -> fake proxy (`llmstack.FakeEngine`); the extension itself (`guard_ext.ts`) runs on the **real Pi** installed on this machine (skipped if absent; never installed by the tests).
Expected values are always written by hand. Each test states the "change that turns it red".
"""
from __future__ import annotations

import inspect
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib

_T = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_T)
for _p in (os.path.join(_REPO, "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm._internal import nodebin  # noqa: E402
from local_llm.agent.pi import guard as GD  # noqa: E402
from local_llm.agent.pi import install as PI  # noqa: E402
from local_llm.agent.pi import loop as PL  # noqa: E402
from local_llm.agent.pi import relay as RL  # noqa: E402
from local_llm.agent.pi import session as SE  # noqa: E402

KEY = "sk-" + "work-pi-loop-test-key"
LIM = GD.Limits(tool_output_chars=1000, total_output_chars=3000)
ROOM = 10 ** 6                       # call_verdict's "how much of the round total is left": plenty
BUSY = ("json", 503, {"error": {"message": "overloaded (HTTP 503, retry after 1s): engine restarting"}}, {"Retry-After": "1"})


def _sse_text(text):
    return ("sse", LS.sse({"choices": [{"delta": {"content": text}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                          {"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 6}}))


def _sse_call(cid, name, args):
    tc = {"index": 0, "id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    return ("sse", LS.sse({"choices": [{"delta": {"role": "assistant", "tool_calls": [tc]}, "finish_reason": None}]},
                          {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                          {"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 6}}))


@pytest.fixture
def box(tmp_path):
    """cwd (work) + one extra directory (ref) + one directory outside the fence (outside), plus a few symlinks pointing outside."""
    work, ref, outside, home = (tmp_path / n for n in ("work", "ref", "outside", "home"))
    for d in (work, ref, outside, home):
        d.mkdir()
    (work / "notes.txt").write_text("today's to-dos", encoding="utf-8")
    (ref / "shared.txt").write_text("shared notes", encoding="utf-8")
    (outside / "secret.txt").write_text("must not be read", encoding="utf-8")
    (work / "out_link").symlink_to(outside)                          # directory link: work/out_link/secret.txt actually lives outside
    (work / "dangling").symlink_to(outside / "new.txt")             # dangling link: writing it = creating a file outside
    (work / "it’s").symlink_to(outside)                        # curly-quote directory name: Pi tries this variant when it cannot find it's/…
    return {"work": str(work), "ref": str(ref), "outside": str(outside), "home": str(home)}


def _policy(box, tools=GD.TIERS["device"], limits=LIM):
    return GD.make_policy(tools=tools, cwd=box["work"], add_dirs=[box["ref"]], limits=limits)


# ── req1 pinned version: frozen interface, extension shipped with the package, stdlib-only runtime ──────────
def test_req1_pinned_interface_of_the_device_loop_is_frozen():
    """Gideon pins by tag: for a given tag the interface / tiers / failure classes must look exactly as written here; changing them means a new release + CHANGELOG.
    Change that turns it red: renaming a run parameter / adding a required parameter / changing a default; changing TIERS; renaming a failure class; Outcome losing a field."""
    sig = inspect.signature(PL.run)
    got = [(p.name, p.kind.name, "-" if p.default is inspect.Parameter.empty else repr(p.default))
           for p in sig.parameters.values() if p.name not in ("ensure", "log")]
    assert got == [("client", "POSITIONAL_OR_KEYWORD", "-"), ("prompt", "KEYWORD_ONLY", "-"), ("tools", "KEYWORD_ONLY", "-"),
                   ("cwd", "KEYWORD_ONLY", "-"), ("limits", "KEYWORD_ONLY", "-"), ("priority", "KEYWORD_ONLY", "-"),
                   ("thinking", "KEYWORD_ONLY", "-"), ("deadline_s", "KEYWORD_ONLY", "-"),
                   ("max_requests", "KEYWORD_ONLY", "-"), ("workdir", "KEYWORD_ONLY", "-"),
                   ("add_dirs", "KEYWORD_ONLY", "()"), ("require_tool_success", "KEYWORD_ONLY", "False"),
                   ("scrub", "KEYWORD_ONLY", "None"), ("system_prompt_file", "KEYWORD_ONLY", "''"),
                   ("cancel", "KEYWORD_ONLY", "None")]
    assert PL.TIERS == {"read": ("read", "ls", "grep", "find"),
                        "write": ("read", "ls", "grep", "find", "write", "edit"),
                        "device": ("read", "ls", "grep", "find", "write", "edit", "bash")}
    assert PL.FAILURES == ("pi_unavailable", "model_unavailable", "rejected", "request_budget", "deadline", "cancelled",
                           "pi_error", "empty_answer", "no_tool_success", "truncated", "guard_unavailable")
    assert [f.name for f in PL.Outcome.__dataclass_fields__.values()] == [
        "ok", "text", "failure", "why", "stage", "calls", "used_chars", "stats", "relay", "workdir"]
    assert [f.name for f in GD.Limits.__dataclass_fields__.values()] == ["tool_output_chars", "total_output_chars"]


def test_req1_guard_extension_ships_with_the_package():
    """The extension is .ts: if it is not in package-data, callers installing by tag do not have it -> Pi starts with `-e` pointing at a missing file.
    Change that turns it red: removing pyproject's package-data / moving the extension file / EXTENSION_PATH pointing elsewhere."""
    with open(os.path.join(_REPO, "pyproject.toml"), "rb") as fh:
        proj = tomllib.load(fh)
    assert proj["project"]["dependencies"] == []
    assert "*.ts" in proj["tool"]["setuptools"]["package-data"]["local_llm.agent.pi"]
    assert os.path.isfile(GD.EXTENSION_PATH) and GD.EXTENSION_PATH.endswith(os.path.join("agent", "pi", "guard_ext.ts"))
    code = _ts_code(open(GD.EXTENSION_PATH, encoding="utf-8").read())
    assert 'pi.on("tool_call"' in code and 'pi.on("tool_result"' in code
    for name in (GD.URL_ENV, GD.TOKEN_FILE_ENV, GD.TIMEOUT_ENV):       # the env protocol exists only in guard.py (behaviour lock: the test running the extension under real node)
        assert 'process.env.%s' % name in code and '"%s"' % name in code, name     # reads it, and deletes it from process.env after loading


def _ts_code(src):
    """TS source with comments stripped (assert on code, never on comments; TS version of test-hygiene rule 6: the extension has no string literal containing `//`)."""
    return re.sub(r"(?m)//.*$", "", re.sub(r"/\*.*?\*/", "", src, flags=re.S))


# ── req2 whitelist ──────────────────────────────────────────────────────────────────────
def test_req2_whitelist_is_required_explicit_and_enforced(box):
    """Required every call, never empty, only Pi's built-in tool names; any call outside the whitelist is blocked (never trust the name the model picked).
    Change that turns it red: empty whitelist treated as everything / unknown names allowed / call_verdict not checking the whitelist."""
    for bad in ((), "device", ("read", "web_search"), ("read", "read")):
        with pytest.raises(ValueError):
            GD.make_policy(tools=bad, cwd=box["work"], add_dirs=(), limits=LIM)
    pol = _policy(box, tools=GD.TIERS["read"])
    assert GD.call_verdict(pol, "read", {"path": "notes.txt"}, ROOM, box["home"]) == ("", "")
    for tool, args in (("bash", {"command": "ls"}), ("write", {"path": "notes.txt", "content": "x"}), ("edit", {"path": "a"})):
        kind, reason = GD.call_verdict(pol, tool, args, ROOM, box["home"])
        assert kind == "not_allowed" and tool in reason and "read, ls, grep, find" in reason
    g = GD.Guard(pol, home=box["home"])
    assert g.on_tool_call("bash", {"command": "rm -rf /"})["block"] is True
    assert g.summary()["calls"] == [{"name": "bash", "id": "", "ok": False, "error": "not_allowed"}]


# ── req3 directory sandbox ──────────────────────────────────────────────────────────────
def test_req3_reads_stay_in_cwd_and_add_dirs_writes_stay_in_cwd(box):
    """Read tools may only read inside cwd + add_dirs, write tools may only write inside cwd; judged by real path (following symlinks).
    Change that turns it red: judging by abspath (one symlink hop escapes) / writes also allowed in add_dirs / `..` not folded / writing through a dangling link."""
    pol, home = _policy(box), box["home"]
    ok_cases = [("read", {"path": "notes.txt"}), ("read", {"path": os.path.join(box["ref"], "shared.txt")}),
                ("ls", {}), ("ls", {"path": ""}), ("grep", {"pattern": "x", "path": box["ref"]}), ("find", {"pattern": "*"}),
                ("write", {"path": "sub/new.txt", "content": "x"}), ("edit", {"path": "notes.txt", "edits": []}),
                ("bash", {"command": "cat /etc/hosts"})]
    for tool, args in ok_cases:
        assert GD.call_verdict(pol, tool, args, ROOM, home) == ("", ""), (tool, args)
    bad_cases = [("read", {"path": "../outside/secret.txt"}), ("read", {"path": os.path.join(box["outside"], "secret.txt")}),
                 ("read", {"path": "out_link/secret.txt"}), ("ls", {"path": "out_link"}), ("grep", {"pattern": "x", "path": "/"}),
                 ("find", {"pattern": "*", "path": ".."}), ("write", {"path": os.path.join(box["ref"], "x.txt"), "content": "x"}),
                 ("write", {"path": "dangling", "content": "x"}), ("edit", {"path": "out_link/secret.txt", "edits": []}),
                 ("read", {"path": "file://evil.example/etc/hosts"})]
    for tool, args in bad_cases:
        kind, reason = GD.call_verdict(pol, tool, args, ROOM, home)
        assert kind == "outside_sandbox" and "path outside the sandbox" in reason, (tool, args)
    for args in ({"path": 7}, {"path": "a\x00b"}, {}, {"path": ""}):                      # read without a path = bad input
        assert GD.call_verdict(pol, "read", args, ROOM, home)[0] == "bad_input", args
    assert GD.call_verdict(pol, "write", {"content": "x"}, ROOM, home)[0] == "bad_input"
    assert GD.call_verdict(pol, "ls", "not-a-dict", ROOM, home)[0] == "bad_input"
    assert GD.call_verdict(pol, "read", {"path": "notes.txt"}, 0, home)[0] == "total_output_limit"
    kind, reason = GD.call_verdict(pol, "write", {"path": os.path.join(box["ref"], "x.txt")}, ROOM, home)
    assert "writing is only allowed in %s" % os.path.realpath(box["work"]) in reason


def test_req3_paths_are_resolved_the_way_pi_resolves_them(box):
    """Before Pi opens a path: strip one leading `@`, Unicode spaces -> plain spaces, expand only `~` / `~/`, `file://` -> path; when `read` cannot find it, it also tries
    curly-quote / NFD / AM-PM variants. A fence that does not resolve the same way checks one path while Pi opens another.
    Change that turns it red: not stripping `@` (`@/etc/hosts` allowed as a relative path inside cwd) / not checking read variants / not recognizing file:// / not expanding `~`."""
    pol, home = _policy(box), box["home"]
    work = os.path.realpath(box["work"])
    for raw in ("@/etc/hosts", "@" + os.path.join(box["outside"], "secret.txt"), "@../outside/secret.txt",
                "~/x.txt", "~", "~/" + os.path.join(work, "notes.txt"),          # ~//<file in cwd>: Pi joins it under home and opens that
                "file://" + os.path.join(box["work"], "notes.txt"),               # file:// is always rejected (WHATWG rules cannot be fully replicated)
                "file://" + work + "/a\\..\\..\\..\\outside/secret.txt", "it's/secret.txt"):
        assert GD.call_verdict(pol, "read", {"path": raw}, ROOM, home)[0] == "outside_sandbox", raw
    for raw in ("@notes.txt", "notes\u00a0.txt", "~user/x", "file:notes.txt"):
        assert GD.call_verdict(pol, "read", {"path": raw}, ROOM, home) == ("", ""), raw
    for raw in ("\udc80/secret.txt", "out\ud800.txt"):                     # lone surrogates: Python and node encode different bytes
        assert GD.call_verdict(pol, "read", {"path": raw}, ROOM, home)[0] == "bad_input", repr(raw)
        assert GD.call_verdict(pol, "write", {"path": raw, "content": "x"}, ROOM, home)[0] == "bad_input", repr(raw)
    no_home = GD.Guard(_policy(box), home="")                                  # HOME is an empty string: every ~ path is rejected
    assert no_home.on_tool_call("read", {"path": "~/notes.txt"}, "e1")["block"] is True
    inner = GD.Guard(_policy(box), home=box["work"])                         # home inside cwd: ~/notes.txt is inside the fence
    assert inner.on_tool_call("read", {"path": "~/notes.txt"}, "h1")["block"] is False
    assert GD.pi_resolve("@a/../b", "/w", "/h") == "/w/b"
    assert GD.pi_resolve("~/a", "/w", "/h") == "/h/a" and GD.pi_resolve("~user/a", "/w", "/h") == "/w/~user/a"
    assert GD.pi_resolve("~//etc/x", "/w", "/h") == "/h/etc/x" and GD.pi_resolve("~/", "/w", "/h") == "/h"
    assert GD.pi_resolve("//etc/hosts", "/w", "/h") == "/etc/hosts" and GD.pi_resolve("file:///etc/x", "/w", "/h") is None
    assert GD.pi_read_variants("/w/it's 1 PM.png") == ["/w/it's 1 PM.png", "/w/it's 1\u202fPM.png", "/w/it\u2019s 1 PM.png"]
    assert GD.pi_read_target(os.path.join(work, "it's", "secret.txt")) == os.path.join(work, "it\u2019s", "secret.txt")
    assert GD.pi_read_target(os.path.join(work, "notes.txt")) == os.path.join(work, "notes.txt")
    cafe = os.path.join(box["ref"], "café")                                       # root directory name with a decomposable char: no false block
    os.mkdir(cafe)
    pol2 = GD.make_policy(tools=GD.TIERS["read"], cwd=cafe, add_dirs=(), limits=LIM)
    assert GD.call_verdict(pol2, "read", {"path": "missing.txt"}, ROOM, home) == ("", "")


# ── req4 output limits ──────────────────────────────────────────────────────────────────
def test_req4_each_result_is_capped_and_marked(box):
    """Per-call limit: the body is cut to tool_output_chars, stating the original length and how much was kept; bash keeps the tail (errors / exit code come last).
    Change that turns it red: no cut / cut without saying so / bash keeps the head too / ledger not recording the cut."""
    g = GD.Guard(_policy(box, limits=GD.Limits(tool_output_chars=10, total_output_chars=100)), home=box["home"])
    out = g.on_tool_result("read", [{"type": "text", "text": "0123456789ABCDEF"}], False)["content"]
    assert out == [{"type": "text", "text": "0123456789\n[result truncated: original 16 chars, returned only the first 10 chars (per-call limit 10 chars)]"}]
    out = g.on_tool_result("bash", [{"type": "text", "text": "noise-noise-exit=1"}], False)["content"]
    assert out == [{"type": "text", "text": "[result truncated: original 18 chars, returned only the last 10 chars (per-call limit 10 chars)]\nise-exit=1"}]
    short = g.on_tool_result("ls", [{"type": "text", "text": "a/\nb"}], False)["content"]
    assert short == [{"type": "text", "text": "a/\nb"}]
    assert [(c["name"], c["chars"], c["kept"], c["cut"]) for c in g.summary()["calls"]] == [
        ("read", 16, 10, "tool"), ("bash", 18, 10, "tool"), ("ls", 4, 4, "")]
    assert g.summary()["used_chars"] == 24 and g.summary()["truncated"] == 2


def test_req4_total_cap_cuts_the_last_result_and_stops_further_tools(box):
    """Total limit: an allowed call reserves min(per-call limit, remaining); results are cut to the reservation and say it was the total limit; after the top is reached no call executes (blocked).
    Change that turns it red: cutting only per call (total unbounded) / allowing tools after the top / a total cut labelled as the per-call limit / images still forwarded after the top."""
    g = GD.Guard(_policy(box, limits=GD.Limits(tool_output_chars=10, total_output_chars=25)), home=box["home"])
    img = {"type": "image", "data": "aGk=", "mimeType": "image/png"}
    for cid in ("c1", "c2"):
        assert g.on_tool_call("read", {"path": "notes.txt"}, cid)["block"] is False
        g.on_tool_result("read", [{"type": "text", "text": "x" * 30}], False, cid)
    assert g.on_tool_call("read", {"path": "notes.txt"}, "c3")["block"] is False
    third = g.on_tool_result("read", [{"type": "text", "text": "y" * 30}, img], False, "c3")["content"]
    assert third[0]["text"] == "yyyyy\n[result truncated: original 30 chars, returned only the first 5 chars (round total limit of 25 chars used up; no more tools will run)]"
    assert third[1] == img
    v = g.on_tool_call("bash", {"command": "echo hi"}, "c4")
    assert v["block"] is True and "reached the limit of 25 chars" in v["reason"]
    late = g.on_tool_result("read", [{"type": "text", "text": "z"}, img], False, "nobody")["content"]   # a result that matches no call
    assert late == [{"type": "text", "text": "\n[result truncated: original 1 chars, returned only the first 0 chars (round total limit of 25 chars used up; no more tools will run)]"
                                             "\n[1 image(s) omitted: this round's total tool output limit reached]"}]
    summ = g.summary()
    assert summ["used_chars"] == 25 and summ["blocked"] == 1 and summ["asked"] == 4
    assert [c.get("cut") for c in summ["calls"] if "kept" in c] == ["tool", "tool", "total", "total"]
    with pytest.raises(ValueError):
        GD.Limits(tool_output_chars=100, total_output_chars=10)
    with pytest.raises(ValueError):
        GD.Limits(tool_output_chars=0, total_output_chars=10)


def test_req4_parallel_batch_is_bounded_before_anything_runs(box):
    """A parallel Pi batch: all tool_call verdicts of the batch come before any result. Reserving budget per call => the call that finds the budget fully reserved is blocked **before it executes**,
    and the reason says "reserved by this batch, call again once the results are back" (block kind total_output_reserved), never "limit reached"; when a result settles it is cut to
    `min(per-call limit, its own reservation + free budget now)`, so if a sibling result comes back short the saved budget goes to later results.
    Change that turns it red: verdicts only count chars already returned (whole batch allowed and executed) / cutting only to the small reservation made at allow time / claiming the top is reached when merely reserved / reservations never settled."""
    lim = GD.Limits(tool_output_chars=10, total_output_chars=25)
    g = GD.Guard(_policy(box, limits=lim), home=box["home"])
    verdicts = [g.on_tool_call("bash", {"command": "echo %d" % i}, "p%d" % i) for i in range(1, 5)]
    assert [v["block"] for v in verdicts] == [False, False, False, True]
    assert "Once their results come back" in verdicts[3]["reason"] and "limit" not in verdicts[3]["reason"]
    assert g.summary()["calls"][-1]["error"] == "total_output_reserved"
    kept = [g.on_tool_result("bash", [{"type": "text", "text": "o" * 30}], False, "p%d" % i)["content"][0]["text"]
            for i in (3, 1, 2)]
    assert kept[0].startswith("[result truncated: original 30 chars, returned only the last 5 chars (only 5 chars left in the round total (limit 25 chars))]")
    assert kept[1].startswith("[result truncated: original 30 chars, returned only the last 10 chars (per-call limit 10 chars)]")
    assert g.summary()["used_chars"] == 25 and g.reserved == 0 and g.holds == {}
    v5 = g.on_tool_call("read", {"path": "notes.txt"}, "p5")
    assert v5["block"] is True and "reached the limit of 25 chars" in v5["reason"]
    g2 = GD.Guard(_policy(box, limits=lim), home=box["home"])                 # a short sibling result: the saved budget goes to later results
    for cid in ("q1", "q2", "q3"):
        assert g2.on_tool_call("bash", {"command": "x"}, cid)["block"] is False
    assert g2.on_tool_result("bash", [{"type": "text", "text": "ab"}], False, "q1")["content"][0]["text"] == "ab"
    third = g2.on_tool_result("bash", [{"type": "text", "text": "z" * 30}], False, "q3")["content"][0]["text"]
    assert third.startswith("[result truncated: original 30 chars, returned only the last 10 chars (per-call limit 10 chars)]")
    g3 = GD.Guard(_policy(box, limits=lim), home=box["home"])                 # the same id / an empty id several times: FIFO settlement, never overwritten or leaked
    assert [g3.on_tool_call("bash", {"command": "x"}, cid)["block"] for cid in ("", "", "dup", "dup")] == [False, False, False, True]
    for cid in ("", "", "dup"):
        g3.on_tool_result("bash", [{"type": "text", "text": "k"}], False, cid)
    assert g3.reserved == 0 and g3.holds == {} and g3.summary()["used_chars"] == 3


def test_scrub_runs_on_every_result_before_it_is_capped_and_a_broken_scrub_withholds(box):
    """Gideon currently runs every tool output through `creds.scrub`: scrubbing happens before clipping (clipping counts scrubbed chars); if the scrub function raises -> the result is withheld, the verdict carries
    isError and a failure is booked; the original never passes. Change that turns it red: scrub not called / clip before scrub / passing the original through when scrub raises."""
    g = GD.Guard(_policy(box, limits=GD.Limits(tool_output_chars=12, total_output_chars=100)), home=box["home"],
                 scrub=lambda t: t.replace("sk-live-0123456789", "***"))
    out = g.on_tool_result("bash", [{"type": "text", "text": "key=sk-live-0123456789 ok"}], False)["content"]
    assert out == [{"type": "text", "text": "key=*** ok"}]

    def broken(_t):
        raise RuntimeError("scrub broke")
    g2 = GD.Guard(_policy(box), home=box["home"], scrub=broken)
    img = {"type": "image", "data": "aGk=", "mimeType": "image/png"}
    v2 = g2.on_tool_result("read", [{"type": "text", "text": "key=sk-live-0123456789"}, img], False)
    assert v2 == {"content": [{"type": "text", "text": "[result withheld: the caller's scrub failed (RuntimeError)]"}], "isError": True}
    assert g2.summary()["calls"][0]["error"] == "scrub_failed" and g2.summary()["succeeded"] == 0


def test_guard_answer_budget_keeps_the_ledger_in_line_with_what_the_model_saw(box):
    """The extension waits at most EXT_TIMEOUT_S for a verdict and blocks / withholds on its own otherwise; if the guard has not decided by ANSWER_BUDGET_S (slow scrub, path on a
    hung mount) -> it also books and answers "block / withhold" -- never book success / count toward the total / reserve budget that can never settle while the model sees "withheld".
    Change that turns it red: ignoring received / allowing and clipping results as usual after the timeout and booking success; a timed-out result not releasing its reservation."""
    assert GD.ANSWER_BUDGET_S < GD.EXT_TIMEOUT_S
    g = GD.Guard(_policy(box), home=box["home"])
    late = time.monotonic() - GD.ANSWER_BUDGET_S - 1
    v = g.on_tool_call("read", {"path": "notes.txt"}, "c1", received=late)
    assert v["block"] is True and "could not decide within" in v["reason"]
    assert g.on_tool_call("read", {"path": "notes.txt"}, "c2", received=time.monotonic())["block"] is False
    r = g.on_tool_result("read", [{"type": "text", "text": "x" * 500}], False, "c2", received=late)
    assert r["isError"] is True and "x" not in r["content"][0]["text"] and "could not decide within" in r["content"][0]["text"]
    s = g.summary()
    assert [(c["id"], c["ok"], c["error"]) for c in s["calls"]] == [("c1", False, "guard_timeout"), ("c2", False, "guard_timeout")]
    assert (s["used_chars"], s["timed_out"], s["succeeded"], s["asked_ids"], s["settled_ids"]) == (0, 2, 0, ["c2"], ["c2"])
    assert g.reserved == 0 and g.holds == {}                    # the timed-out, withheld result also settled its reservation


class _SlowScrubGuard(GD.Guard):
    """A hanging scrub function (gated by an event, never by summing sleep durations)."""

    def __init__(self, *a, gate, **kw):
        super().__init__(*a, scrub=lambda t: (gate.wait(2.0), t)[1], **kw)


def test_relay_hands_the_guard_the_time_it_received_the_request(box, tmp_path, monkeypatch):
    """The guard's verdict budget counts from when the **relay received the request** (the caller's scrub is included): if the relay does not hand the receive time to the guard, the budget means nothing.
    Change that turns it red: the relay calling the guard without received."""
    monkeypatch.setattr(GD, "ANSWER_BUDGET_S", 0.5)
    gate = threading.Event()                     # never released: scrub hangs for the full 2s, far beyond the 0.5s budget
    up = LS.FakeEngine([_sse_text("x")], caps=LS.caps_dict(tmp_path))
    g = _SlowScrubGuard(_policy(box), home=box["home"], gate=gate)
    r = RL.Relay(LS.Kit(keys=(KEY,)).client(up.base_url), thinking="off", priority="background",
                 log_path=str(tmp_path / "r.jsonl"), guard=g).start()
    import http.client
    port = int(r.base_url.split(":")[2].split("/")[0])

    def post(sub, body):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", "/local_llm/guard" + sub, body=json.dumps(body), headers={"authorization": "Bearer " + r.guard_token})
        resp = c.getresponse()
        out = (resp.status, json.loads(resp.read()))
        c.close()
        return out
    try:
        st, v = post("/tool_call", {"tool": "read", "input": {"path": "notes.txt"}, "id": "c1"})
        assert st == 200 and v["block"] is False
        st, v = post("/tool_result", {"tool": "read", "content": [{"type": "text", "text": "today's to-dos"}], "isError": False,
                                      "id": "c1"})
    finally:
        gate.set()
        r.close()
        up.close()
    assert st == 200 and v["isError"] is True and "today's to-dos" not in json.dumps(v, ensure_ascii=False)
    assert [(c["id"], c["error"]) for c in g.summary()["calls"]] == [("c1", "guard_timeout")]


# ── The relay's guard endpoint ─────────────────────────────────────────────────────────
FAKE_PI = r'''
import json, os, sys, urllib.error, urllib.request
prov = json.load(open(os.path.join(os.environ["PI_CODING_AGENT_DIR"], "models.json")))["providers"]["local"]
token = os.environ[prov["apiKey"][1:]]
plan = json.load(open(os.environ["FAKE_PI_PLAN"]))

def post(url, body, tok):
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(),
                                 headers={"authorization": "Bearer " + tok, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()

gurl, tfile = os.environ.get("LOCAL_LLM_GUARD_URL", ""), os.environ.get("LOCAL_LLM_GUARD_TOKEN_FILE", "")
gtok, tmode = "", None
if tfile:                                   # like the extension: delete right after reading
    tmode = oct(os.stat(tfile).st_mode & 0o777)
    gtok = open(tfile).read().strip()
    os.unlink(tfile)
rec = {"argv": sys.argv, "guard_url": gurl, "same_token": gtok == token, "token_mode": tmode,
       "token_in_env": bool(gtok) and any(gtok in v for v in os.environ.values()),
       "timeout_ms": os.environ.get("LOCAL_LLM_GUARD_TIMEOUT_MS"), "tmpdir": os.environ.get("TMPDIR"),
       "no_compile_cache": os.environ.get("NODE_DISABLE_COMPILE_CACHE"), "verdicts": []}
for call in plan.get("calls", []):          # like the extension: ask tool_call first, and only if allowed "execute" and send tool_result
    st, body = post(gurl + "/tool_call", {"tool": call["tool"], "input": call["input"]}, gtok)
    v = json.loads(body)
    if v.get("block") is False:
        st, body = post(gurl + "/tool_result", {"tool": call["tool"], "isError": False,
                                                 "content": [{"type": "text", "text": call["result"]}]}, gtok)
        v["content"] = json.loads(body)["content"]
    rec["verdicts"].append(v)
json.dump(rec, open(plan["record"], "w"), ensure_ascii=False)
text, err = "", ""
for _ in range(plan.get("requests", 1)):
    st, raw = post(prov["baseUrl"] + "/chat/completions", {"stream": True, "messages": [{"role": "user", "content": "x"}]}, token)
    if st != 200:
        err = "HTTP %s %s" % (st, raw[:200])
        if plan.get("retry_on_error"):          # like Pi's auto retry: send another one after an error
            continue
        break
    for ln in raw.splitlines():
        if ln.startswith("data:") and "[DONE]" not in ln:
            for ch in json.loads(ln[5:]).get("choices") or []:
                text += (ch.get("delta") or {}).get("content") or ""
say = plan.get("say", text)
print(json.dumps({"type": "turn_start"}), flush=True)
for i, name in enumerate(plan.get("unasked_tools", [])):     # extension not wired in: Pi really ran the tool, but the guard was never asked
    print(json.dumps({"type": "tool_execution_start", "toolName": name, "toolCallId": "u%d" % i}), flush=True)
    print(json.dumps({"type": "tool_execution_end", "toolName": name, "toolCallId": "u%d" % i, "durationMs": 3}), flush=True)
for i, name in enumerate(plan.get("rejected_tools", [])):    # Pi rejected it before the hooks (argument validation failed): a start, and an end without durationMs
    print(json.dumps({"type": "tool_execution_start", "toolName": name, "toolCallId": "r%d" % i}), flush=True)
    print(json.dumps({"type": "tool_execution_end", "toolName": name, "toolCallId": "r%d" % i, "isError": True}), flush=True)
if plan.get("pre_say"):
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse",
                      "content": [{"type": "text", "text": plan["pre_say"]}]}}, ensure_ascii=False), flush=True)
stop = "error" if err else plan.get("stop", "stop")
msg = {"role": "assistant", "stopReason": stop, "content": [{"type": "text", "text": say}]}
if err:
    msg["errorMessage"] = err
print(json.dumps({"type": "message_end", "message": msg}, ensure_ascii=False), flush=True)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
sys.exit(0)                                      # real Pi 1.4.0 --mode json: exit code 0 even on errors
'''


@pytest.fixture
def fake_pi(tmp_path, monkeypatch):
    script = tmp_path / "fakepi.py"
    script.write_text(FAKE_PI, encoding="utf-8")
    n = itertools.count()

    def make(**plan):
        i = next(n)
        plan.setdefault("record", str(tmp_path / ("rec-%d.json" % i)))
        p = tmp_path / ("plan-%d.json" % i)
        p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setenv("FAKE_PI_PLAN", str(p))
        return (lambda **_k: {"ok": True, "node": sys.executable, "cli": str(script), "why": ""}), plan["record"]
    return make


def _run(client, box, ensure, tmp_path, **kw):
    args = dict(prompt="organize the to-dos", tools=GD.TIERS["read"], cwd=box["work"], add_dirs=[box["ref"]], limits=LIM,
                priority="background", thinking="off", deadline_s=60, max_requests=4, workdir=str(tmp_path / "w"))
    args.update(kw)
    return PL.run(client, ensure=ensure, **args)


def test_loop_wires_whitelist_extension_and_guard_into_pi(box, fake_pi, tmp_path):
    """loop.run -> Pi argv carries `-e <guard extension>` and `--tools <whitelist>`, env has the guard URL, timeout and token file (a separate token, 0600,
    never in env); the verdicts the extension gets are the guard's; ledger / usage returned; the real key only reaches upstream; Pi's temp dir is private and deleted afterwards.
    Change that turns it red: extension not loaded / whitelist not passed / relay without the guard endpoint / ledger not returned / guard token same as the relay token or in env /
    TMPDIR not switched (the full text of over-long bash output lands in a shared temp dir) / not deleted afterwards."""
    ensure, rec_path = fake_pi(calls=[{"tool": "read", "input": {"path": "notes.txt"}, "result": "x" * 1500},
                                      {"tool": "read", "input": {"path": "@/etc/hosts"}, "result": "should not get here"},
                                      {"tool": "bash", "input": {"command": "id"}, "result": "should not get here"}])
    up = LS.FakeEngine([_sse_text("To-do: buy groceries")], caps=LS.caps_dict(tmp_path))
    try:
        out = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure, tmp_path)
    finally:
        up.close()
    rec = json.load(open(rec_path, encoding="utf-8"))
    argv = rec["argv"]
    assert argv[argv.index("-e") + 1] == GD.EXTENSION_PATH and argv[argv.index("--tools") + 1] == "read,ls,grep,find"
    assert rec["guard_url"].startswith("http://127.0.0.1:") and rec["guard_url"].endswith("/local_llm/guard")
    # the guard token is a separate one, only in the 0600 file (never in env: bash children would inherit it); the timeout comes from Python; Pi's temp dir is private and deleted afterwards
    assert rec["same_token"] is False and rec["token_in_env"] is False and rec["token_mode"] == "0o600"
    assert rec["timeout_ms"] == str(GD.EXT_TIMEOUT_S * 1000) and rec["no_compile_cache"] == "1"
    assert os.path.basename(rec["tmpdir"]).startswith(SE.TMP_PREFIX) and not os.path.exists(rec["tmpdir"])
    assert not os.path.exists(tmp_path / "w" / SE.GUARD_TOKEN_FILE)
    v1, v2, v3 = rec["verdicts"]
    assert v1["block"] is False and v1["content"][0]["text"].endswith("(per-call limit 1000 chars)]")
    assert v2["block"] is True and "path outside the sandbox" in v2["reason"]
    assert v3["block"] is True and "whitelist" in v3["reason"]
    assert out.ok and out.text == "To-do: buy groceries" and out.failure == "" and out.stage == "run"
    assert [(c["name"], c["ok"], c["error"]) for c in out.calls] == [
        ("read", True, ""), ("read", False, "outside_sandbox"), ("bash", False, "not_allowed")]
    assert out.used_chars == 1000 and out.relay["totals"]["requests"] == 1
    assert up.seen[0]["headers"].get("authorization") == "Bearer " + KEY
    assert KEY not in (tmp_path / "w" / SE.RELAY_LOG).read_text(encoding="utf-8")


def test_guard_endpoints_need_the_token_and_refuse_garbage(box, tmp_path):
    """The guard endpoint only accepts the guard token and model requests only accept the relay token (not interchangeable: bash holding the relay token left in Pi's env still cannot reach the guard endpoint);
    a relay without a guard has no endpoint; unrecognized requests get a non-200 (the extension then blocks).
    Change that turns it red: guard endpoint not checking the token / accepting the relay token / allowing without a guard / a bad request answered 200."""
    import http.client
    from local_llm.agent.pi import relay as RL
    up = LS.FakeEngine([_sse_text("x")], caps=LS.caps_dict(tmp_path))
    client = LS.Kit(keys=(KEY,)).client(up.base_url)
    relays = [RL.Relay(client, thinking="off", priority="background", log_path=str(tmp_path / "a.jsonl"),
                       guard=GD.Guard(_policy(box), home=box["home"])).start(),
              RL.Relay(client, thinking="off", priority="background", log_path=str(tmp_path / "b.jsonl")).start(),
              RL.Relay(client, thinking="off", priority="background", log_path=str(tmp_path / "c.jsonl"),
                       guard=_BrokenGuard(_policy(box), home=box["home"])).start()]

    def post(r, sub, body, token, prefix="/local_llm/guard"):
        port = int(r.base_url.split(":")[2].split("/")[0])
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", prefix + sub, body=body, headers={"authorization": "Bearer " + token})
        resp = c.getresponse()
        data = resp.read()
        c.close()
        return resp.status, data
    try:
        good, bare, broken = relays
        assert good.guard_token != good.token
        st, data = post(good, "/tool_call", json.dumps({"tool": "read", "input": {"path": "/etc/hosts"}}), good.guard_token)
        assert st == 200 and json.loads(data)["block"] is True
        assert post(good, "/tool_call", json.dumps({"tool": "read", "input": {}}), "wrong")[0] == 401
        assert post(good, "/tool_call", json.dumps({"tool": "read", "input": {}}), good.token)[0] == 401   # the relay token does not work here
        assert post(good, "", "{}", good.guard_token, prefix="/v1/chat/completions")[0] == 401             # nor the other way round
        assert post(good, "/tool_call", "not json", good.guard_token)[0] == 400
        assert post(good, "/tool_call", "[1]", good.guard_token)[0] == 400
        assert post(good, "/nope", "{}", good.guard_token)[0] == 404
        assert post(bare, "/tool_call", json.dumps({"tool": "read", "input": {}}), bare.guard_token)[0] == 404
        st, data = post(broken, "/tool_result", json.dumps({"tool": "read", "content": []}), broken.guard_token)
        assert st == 500 and b"guard failed: RuntimeError" in data           # the guard itself raised: a clear 500, the extension then withholds
        assert good.summary()["totals"]["requests"] == 0             # guard requests do not count as model requests
        # a tool result containing lone surrogates (Pi cuts lines itself and can split them): the reply is ASCII-escaped, never a handler-thread crash into a disconnect
        st, data = post(good, "/tool_result", json.dumps({"tool": "grep", "content": [{"type": "text", "text": "a\ud800b"}],
                                                          "isError": False}), good.guard_token)
        assert st == 200 and json.loads(data)["content"][0]["text"] == "a\ud800b"
    finally:
        for r in relays:
            r.close()
        up.close()


# ── req5 model unavailable: explicit error, never a made-up / empty answer ──────────────────────────────
def test_req5_model_unavailable_is_an_explicit_failure_with_no_text(box, fake_pi, tmp_path):
    """Proxy unreachable -> Pi not started, `model_unavailable`; upstream answers 503 (engine restarting) after Pi said "let me look first" -> still `model_unavailable`,
    `text` empty (a half-finished sentence is never handed out as the answer), `why` says what upstream answered; key unavailable -> also an explicit failure.
    Change that turns it red: returning the last assistant message as text on failure / reporting an upstream failure as pi_error / empty why."""
    ensure, _rec = fake_pi(say="let me look at the files first")
    down = _run(LS.Kit(keys=(KEY,)).client("http://127.0.0.1:%d/v1" % LS.closed_port()), box, ensure, tmp_path)
    assert (down.ok, down.failure, down.stage, down.text) == (False, "model_unavailable", "relay", "")
    assert "relay failed to start" in down.why and down.calls == []
    up = LS.FakeEngine([BUSY], caps=LS.caps_dict(tmp_path))
    try:
        busy = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure, tmp_path, workdir=str(tmp_path / "w2"))
    finally:
        up.close()
    assert (busy.ok, busy.failure, busy.stage, busy.text) == (False, "model_unavailable", "run", "")
    assert "503" in busy.why and "engine restarting" in busy.why
    up2 = LS.FakeEngine([_sse_text("should not get here")], caps=LS.caps_dict(tmp_path))

    def no_key(force=False):
        raise KeyError("key file is gone")
    try:
        nokey = _run(LS.Kit(keys=(KEY,)).client(up2.base_url, key=no_key), box, ensure, tmp_path, workdir=str(tmp_path / "w3"))
    finally:
        up2.close()
    assert (nokey.ok, nokey.failure, nokey.text) == (False, "model_unavailable", "")
    assert "401" in nokey.why and up2.seen == []


def test_req5_empty_or_unverified_answers_are_not_passed_off(box, fake_pi, tmp_path):
    """Pi finishes normally but the answer is empty -> `empty_answer` (never hand out an empty template); tool success required but none succeeded -> `no_tool_success`, text cleared too.
    Change that turns it red: empty answer counted as ok / require_tool_success ignored / text still given on failure."""
    ensure, _ = fake_pi(say="   ")
    up = LS.FakeEngine([_sse_text("")], caps=LS.caps_dict(tmp_path))
    try:
        empty = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure, tmp_path)
        ensure2, _ = fake_pi(calls=[{"tool": "read", "input": {"path": "/etc/hosts"}, "result": "-"}], say="made-up answer")
        made_up = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure2, tmp_path, workdir=str(tmp_path / "w2"),
                       require_tool_success=True)
        ensure3, _ = fake_pi(calls=[{"tool": "read", "input": {"path": "notes.txt"}, "result": "today's to-dos"}], say="real answer")
        real = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure3, tmp_path, workdir=str(tmp_path / "w3"),
                    require_tool_success=True)
    finally:
        up.close()
    assert (empty.ok, empty.failure, empty.text) == (False, "empty_answer", "")
    assert (made_up.ok, made_up.failure, made_up.text) == (False, "no_tool_success", "") and "blocked 1 times" in made_up.why
    assert (real.ok, real.text) == (True, "real answer")


def test_req5_pi_exit_code_zero_is_not_success(box, fake_pi, tmp_path):
    """Real Pi under --mode json exits 0 with an end event even when the model errors / the answer is truncated: judge by the last stopReason. An answer that hit the cap and got truncated -> `truncated`;
    guard misses -> `guard_unavailable`; a very long last answer (event line over the on-disk cap) is still taken, never falling back to an earlier mid-way message.
    Change that turns it red: looking only at the exit code / truncated answer counted as ok / misses treated as normal / final_text read back from the clipped event file."""
    up = LS.FakeEngine([_sse_text("x")], caps=LS.caps_dict(tmp_path))
    try:
        cut = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, fake_pi(say="half a sentence", stop="length")[0], tmp_path,
                   workdir=str(tmp_path / "w1"))
        unasked = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, fake_pi(say="answer", unasked_tools=["read", "bash"])[0],
                       tmp_path, workdir=str(tmp_path / "w2"))
        bad_args = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box,
                        fake_pi(say="answer", rejected_tools=["read", "read"])[0], tmp_path, workdir=str(tmp_path / "w4"))
        long_answer = "L" * 30000
        long = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, fake_pi(pre_say="let me look first", say=long_answer)[0], tmp_path,
                    workdir=str(tmp_path / "w3"))
    finally:
        up.close()
    assert (cut.ok, cut.failure, cut.text) == (False, "truncated", "")
    assert (unasked.ok, unasked.failure, unasked.text) == (False, "guard_unavailable", "") and "1 tool call(s)" in unasked.why
    assert long.ok and long.text == long_answer
    assert (bad_args.ok, bad_args.text) == (True, "answer")          # calls with bad arguments that Pi rejected itself are not "guard misses"


def test_deadline_with_the_retry_still_in_flight_is_a_deadline_not_model_unavailable(box, fake_pi, tmp_path):
    """Pi's previous request got a 503 from upstream and the wall clock runs out while the auto-retried one is still queued -- relay shutdown must cut that in-flight request (upstream sees the hang-up)
    and book it before the summary is taken (as Pi disconnecting), so the "last" one is it => `deadline`, never the earlier, already-finished 503 reported as `model_unavailable`.
    Change that turns it red: shutdown not cutting in-flight requests / session taking the summary before close / the cut request booked as an upstream failure."""
    ensure, _rec = fake_pi(requests=2, retry_on_error=True)
    up = LS.FakeEngine([BUSY, ("hang_watch", 30)], caps=LS.caps_dict(tmp_path))
    try:
        out = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure, tmp_path, deadline_s=2)
        assert up.gone_evt.wait(5) and up.gone == [1]          # the retry: the relay hung up on upstream at shutdown
    finally:
        up.close()
    assert (out.ok, out.failure, out.text) == (False, "deadline", ""), (out.failure, out.why, out.relay)
    assert out.relay["totals"]["requests"] == 2
    assert out.relay["last"]["error"] == "%s: %s" % (RL.CLIENT_CLOSED, RL.RELAY_CLOSED)


def test_pi_that_cannot_start_says_why(box, tmp_path):
    """Pi fails to start (e.g. the extension fails to load, nothing in the event stream) -> `pi_error`, with Pi's stderr in `why`. Change that turns it red: reporting only "exit code 1"."""
    p = tmp_path / "fakepi_dead.py"
    p.write_text("import sys\nsys.stderr.write('Failed to load extension guard_ext.ts: SyntaxError\\n')\nsys.exit(1)\n",
                 encoding="utf-8")
    up = LS.FakeEngine([_sse_text("x")], caps=LS.caps_dict(tmp_path))
    try:
        out = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box,
                   lambda **_k: {"ok": True, "node": sys.executable, "cli": str(p), "why": ""}, tmp_path)
    finally:
        up.close()
    assert (out.ok, out.failure, out.text) == (False, "pi_error", "")
    assert "Pi exit code 1" in out.why and "Failed to load extension guard_ext.ts" in out.why


def test_classify_names_every_way_a_run_can_end():
    """Failure classification (pure) as a hand-written table. Change that turns it red: budget / wall clock / cancel / rejected level merged into one class; Pi disconnecting itself treated as an upstream failure."""
    def res(**kw):
        base = {"ok": False, "stage": "run", "why": "boom", "why_killed": "", "final_text": "said half a sentence", "relay": {}, "guard": {}}
        base.update(kw)
        return base
    cases = [(res(stage="install", why="no node"), "pi_unavailable"),
             (res(stage="relay", relay_error="ValueError"), "rejected"),
             (res(stage="relay", relay_error="CapsError"), "model_unavailable"),
             (res(relay={"last": {"status": 502, "error": "upstream unreachable: x"}}), "model_unavailable"),
             (res(relay={"last": {"status": 200, "error": "upstream stream broke: timeout"}}), "model_unavailable"),
             (res(relay={"last": {"status": 200, "error": "client closed the stream: BrokenPipeError"}},
                  why_killed="wall-clock budget exhausted"), "deadline"),
             (res(relay={"last": {"status": 400, "error": "", "refused": "request budget exhausted for this case"},
                         "totals": {"refused": 1}}), "request_budget"),
             (res(why_killed="cancelled"), "cancelled"),
             (res(relay={"last": {"status": 200, "error": ""}}), "pi_error"),
             (res(ok=True, final_text=" "), "empty_answer"),
             (res(ok=True, final_text="half", stats={"last_stop": "length"}), "truncated"),
             (res(ok=True, stats={"executed": [["read", "a"], ["read", "b"]]},
                  guard={"tools": ["read"], "asked_ids": ["a", "b"], "settled_ids": ["a"]}), "guard_unavailable"),
             (res(relay={"last": {"status": 400, "error": "Protected conversation ... original context preserved."}}),
              "rejected"),
             (res(relay={"last": {"status": 200, "error": "preempted by an interactive request"}}), "model_unavailable"),
             (res(relay={"last": {"status": 400, "error": "", "refused": "case wall-clock budget exhausted"},
                         "totals": {"refused": 1}}), "deadline"),
             (res(why_killed="cancelled", relay={"last": {"status": 503, "error": "overloaded"}}), "cancelled")]
    for r, want in cases:
        ok, failure, why = PL.classify(r, require_tool_success=False)
        assert (ok, failure) == (False, want) and why, (r, want)
    assert PL.classify(res(ok=True, final_text="fine"), require_tool_success=False) == (True, "", "")
    ok_run = res(ok=True, final_text="fine", stats={"executed": [["read", "a"], ["bash", "z"]]},
                 guard={"tools": ["read"], "asked_ids": ["a"], "settled_ids": ["a"]})     # calls outside the whitelist (not registered with Pi) do not count
    assert PL.classify(ok_run, require_tool_success=False) == (True, "", "")


def test_prompt_env_and_extension_hardening():
    """A prompt starting with @ / - gets a leading space (Pi treats @x as "read file x into the first message", bypassing every hook); Pi's env keeps loopback off the proxy, keeps the extension off
    tmpdir's transpile cache, keeps node's compile cache out of the shared tmpdir, and with a private tmpdir points all three keys there; both extension catches fail closed (has teeth even on machines without Pi).
    Change that turns it red: prompt passed verbatim as a positional argument / NO_PROXY without loopback / jiti or node compile cache not disabled / only one tmpdir key set / extension catch allowing or rethrowing."""
    from local_llm.agent.pi import runner as RN
    assert RN.argv(node="/n", cli="/c", model_id="m", thinking="off", prompt="@notes.txt summarize it")[-1] == " @notes.txt summarize it"
    assert RN.argv(node="/n", cli="/c", model_id="m", thinking="off", prompt="- buy groceries")[-1] == " - buy groceries"
    assert RN.argv(node="/n", cli="/c", model_id="m", thinking="off", prompt="normal")[-1] == "normal"
    env = RN.env_for(agent_dir="/a", node="/bin/node", token_env="T", token="t", base={"NO_PROXY": "corp.example"})
    assert env["NO_PROXY"] == env["no_proxy"] == "corp.example,127.0.0.1,localhost"     # both merged into one; the lowercase one never overwrites the original exclusions
    assert env["JITI_FS_CACHE"] == "false" and env["NODE_DISABLE_COMPILE_CACHE"] == "1"    # neither compile cache lands in the shared tmpdir
    assert "TMPDIR" not in env                                                            # no tmpdir given = leave the caller's alone
    priv = RN.env_for(agent_dir="/a", node="/bin/node", token_env="T", token="t", base={"TMPDIR": "/tmp/"}, tmpdir="/p/t")
    assert (priv["TMPDIR"], priv["TMP"], priv["TEMP"]) == ("/p/t", "/p/t", "/p/t")
    src = open(GD.EXTENSION_PATH, encoding="utf-8").read()
    call_part, result_part = src.split('pi.on("tool_result"')
    assert "if (v && v.block === false) {\n\t\t\t\treturn undefined;" in call_part and call_part.count("return undefined") == 1
    assert call_part.split("catch (e) {")[1].lstrip().startswith("return { block: true,")
    after = result_part.split("catch (e) {")[1].lstrip()
    assert after.startswith("return {") and "isError: true" in after[:300]
    assert "throw" not in after.split("});")[0]
    assert src.count("details: {}") == 3
    assert call_part.count("id: event.toolCallId") == 1 and result_part.count("id: event.toolCallId") == 1   # reservations settle by it
    assert "v.isError === true ?" in result_part                     # a result withheld for a failed scrub is flagged as an error on the Pi side too


# ── The extension itself: the real Pi installed on this machine (skipped if absent; never installed by tests) ──────────────
def _installed_pi():
    home, node = PI.pi_home(), nodebin.find("node")
    cli = PI.cli_path(home)
    if not node or not os.path.isfile(cli) or not PI.usable(home, node, cli):
        return None
    return lambda **_k: {"ok": True, "node": node, "cli": cli, "why": ""}


def _tool_msgs(engine):
    return [m for m in engine.seen[-1]["body"]["messages"] if m.get("role") == "tool"]


def test_real_pi_guard_extension_blocks_and_clips(box, tmp_path):
    """Real Pi 1.4.0 + `guard_ext.ts`: `@/etc/hosts` and symlink escapes are blocked and the model gets an error saying so; a large result is cut to the per-call limit and labelled;
    bash outside the whitelist is not even registered with Pi. Change that turns it red: extension not loaded / guard not asked / result not replaced / whitelist not passed to Pi."""
    ensure = _installed_pi()
    if ensure is None:
        pytest.skip("pinned Pi not installed on this machine (local-llm pi ensure); skipping the real-Pi extension test")
    lines = ["%04d-%s" % (i, "x" * 20) for i in range(3000)]
    lines[100] = "MIDDLE-" + "x" * 18                       # beyond the 1000-char per-call limit, within Pi's own 50KB cut
    (tmp_path / "work" / "big.txt").write_text("\n".join(lines) + "\nTAIL", encoding="utf-8")
    up = LS.FakeEngine([_sse_call("c1", "read", {"path": "@/etc/hosts"}), _sse_call("c2", "read", {"path": "out_link/secret.txt"}),
                        _sse_call("c3", "read", {"path": "big.txt"}), _sse_call("c4", "bash", {"command": "id"}),
                        _sse_call("c5", "read", {"nope": 1}), _sse_text("done reading")], caps=LS.caps_dict(tmp_path))
    try:
        out = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure, tmp_path, deadline_s=120, max_requests=8)
    finally:
        up.close()
    assert out.ok and out.text == "done reading", (out.failure, out.why, out.stats)
    assert [t["function"]["name"] for t in up.seen[0]["body"]["tools"]] == ["read", "ls", "grep", "find"]
    msgs = _tool_msgs(up)
    assert [m["tool_call_id"] for m in msgs] == ["c1", "c2", "c3", "c4", "c5"]
    assert "path outside the sandbox: @/etc/hosts" in msgs[0]["content"] and "path outside the sandbox: out_link/secret.txt" in msgs[1]["content"]
    assert "must not be read" not in json.dumps(up.seen[-1]["body"], ensure_ascii=False)
    assert msgs[2]["content"].startswith("0000-") and "[result truncated: original" in msgs[2]["content"]
    assert "MIDDLE" not in msgs[2]["content"] and "TAIL" not in msgs[2]["content"]
    events = (tmp_path / "w" / SE.EVENTS).read_text(encoding="utf-8")
    assert "MIDDLE" not in events            # details cleared: the 50KB original in details from Pi's own truncation never lands in the event stream
    assert "bash" in msgs[3]["content"] and "not found" in msgs[3]["content"]
    assert "path" in msgs[4]["content"]       # argument validation failed: Pi rejected it before the hooks; not counted as a "guard miss" (out.ok stays True)
    assert [(c["name"], c["error"] or c.get("cut")) for c in out.calls] == [
        ("read", "outside_sandbox"), ("read", "outside_sandbox"), ("read", "tool")]


class _BrokenGuard(GD.Guard):
    """A broken guard: the verdict raises for calls whose path contains secret; every result verdict raises."""

    def on_tool_call(self, tool, args, call_id="", received=None):
        if "secret" in json.dumps(args):
            raise RuntimeError("guard bug")
        return super().on_tool_call(tool, args, call_id, received=received)

    def on_tool_result(self, tool, content, is_error, call_id="", received=None):
        raise RuntimeError("guard bug")


def test_real_pi_guard_extension_fails_closed(box, tmp_path):
    """When the guard cannot answer (endpoint raises / disconnects) the extension blocks: the call is not executed, the result is withheld, the model never sees the file contents.
    Change that turns it red: the extension allowing after its catch (return undefined) / passing the original result through when the result verdict fails."""
    ensure = _installed_pi()
    if ensure is None:
        pytest.skip("pinned Pi not installed on this machine (local-llm pi ensure); skipping the real-Pi extension test")
    up = LS.FakeEngine([_sse_call("c1", "read", {"path": "secret_notes.txt"}), _sse_call("c2", "read", {"path": "notes.txt"}),
                        _sse_text("ok")], caps=LS.caps_dict(tmp_path))
    (tmp_path / "work" / "secret_notes.txt").write_text("confidential content", encoding="utf-8")
    try:
        res = SE.run_once(LS.Kit(keys=(KEY,)).client(up.base_url), prompt="read", cwd=box["work"], priority="background",
                          thinking="off", workdir=str(tmp_path / "w"), deadline_s=120, max_requests=6, ensure=ensure,
                          guard=_BrokenGuard(_policy(box), home=box["home"]))
    finally:
        up.close()
    assert res["ok"], res
    body = json.dumps(up.seen[-1]["body"], ensure_ascii=False)
    assert "confidential content" not in body and "today's to-dos" not in body
    msgs = _tool_msgs(up)
    assert msgs[0]["content"].startswith("local_llm guard verdict unavailable; this tool call is not executed: ")       # fallback text in the same style as the guard's reasons
    assert msgs[1]["content"].startswith("[result withheld: local_llm guard verdict unavailable]")


# ── The extension itself, without Pi: node loads the packaged .ts directly (node's built-in type stripping; skipped if absent) ──────────
NODE_HARNESS = r'''
import { existsSync } from "node:fs";
import { pathToFileURL } from "node:url";
const [ext, tokenFile, mode] = process.argv.slice(2);
const mod = await import(pathToFileURL(ext).href);
const on = {};
mod.default({ on: (name, fn) => { on[name] = fn; } });
const out = { env_left: Object.keys(process.env).filter((k) => k.startsWith("LOCAL_LLM_GUARD")),
              token_file_left: existsSync(tokenFile), runs: [] };
const call = { toolName: "read", input: { path: "notes.txt" }, toolCallId: "c1" };
const outside = { toolName: "read", input: { path: "/etc/hosts" }, toolCallId: "c2" };
const result = { toolName: "read", content: [{ type: "text", text: "RESULT-BODY" }], isError: false, toolCallId: "c1" };
const live = { signal: new AbortController().signal };
const aborted = { signal: AbortSignal.abort() };
const inactive = { get signal() { throw new Error("extension runner inactive"); } };
async function run(name, f) {
  const t0 = Date.now();
  const r = await f();
  out.runs.push({ name, ms: Date.now() - t0, r: r === undefined ? null : r });
}
if (mode === "relay") {
  await run("call", () => on.tool_call(call, live));
  await run("outside", () => on.tool_call(outside, inactive));
  await run("result", () => on.tool_result(result, live));
} else if (mode === "aborted") {
  await run("call", () => on.tool_call(call, aborted));
  await run("result", () => on.tool_result(result, aborted));
} else {
  await run("call", () => on.tool_call(call, inactive));
}
process.stdout.write(JSON.stringify(out) + "\n");
'''


def _node_with_ts():
    node = nodebin.find("node")
    if not node:
        return None
    r = subprocess.run([node, "-p", "process.features.typescript || ''"], capture_output=True, text=True, timeout=30)
    return node if r.returncode == 0 and r.stdout.strip() not in ("", "false", "undefined") else None


class _Mute:
    """Accepts the connection and never answers: what a guard that cannot answer looks like (reaped by close())."""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.conns = []
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _a = self.srv.accept()
            except OSError:
                return
            self.conns.append(c)

    def close(self):
        self.srv.close()
        for c in self.conns:
            c.close()


def _run_ext(node, tmp_path, name, env_extra, mode, token="t"):
    tok = tmp_path / ("tok-" + name)
    tok.write_text(token, encoding="utf-8")
    os.chmod(tok, 0o600)
    h = tmp_path / "harness.mjs"
    h.write_text(NODE_HARNESS, encoding="utf-8")
    env = dict({"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), GD.TOKEN_FILE_ENV: str(tok)}, **env_extra)
    r = subprocess.run([node, str(h), GD.EXTENSION_PATH, str(tok), mode], capture_output=True, text=True, timeout=90,
                       env=env, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_guard_extension_reads_a_file_token_and_stops_waiting_when_pi_cancels(box, tmp_path):
    """The extension takes the guard token from a 0600 file, deletes it after reading, and removes the guard's env keys from process.env (Pi builds bash's env from process.env live);
    the timeout comes only from the env Python sets (missing = missing config, block on the spot); when Pi cancels the round (ctx.signal) the guard request is cut at once and it blocks / withholds;
    a throwing ctx.signal getter still asks the guard; the fallback text matches the guard's wording.
    Change that turns it red: token back in env / file not deleted after reading / env keys not deleted / ctx.signal not wired (waits for the full timeout) / blocking the whole call when reading ctx.signal throws /
    a separate timeout number in the .ts / fallback text reworded."""
    node = _node_with_ts()
    if node is None:
        pytest.skip("node has no built-in TS type stripping; skipping the extension's node behaviour test (a separate real-Pi test exists)")
    up = LS.FakeEngine([_sse_text("x")], caps=LS.caps_dict(tmp_path))
    g = GD.Guard(_policy(box), home=box["home"])
    r = RL.Relay(LS.Kit(keys=(KEY,)).client(up.base_url), thinking="off", priority="background",
                 log_path=str(tmp_path / "r.jsonl"), guard=g).start()
    mute = _Mute()
    hang = {GD.URL_ENV: "http://127.0.0.1:%d/g" % mute.port}
    try:
        real = _run_ext(node, tmp_path, "real", {GD.URL_ENV: r.guard_url, GD.TIMEOUT_ENV: str(GD.EXT_TIMEOUT_S * 1000)},
                        "relay", token=r.guard_token)
        wrong = _run_ext(node, tmp_path, "wrong", {GD.URL_ENV: r.guard_url, GD.TIMEOUT_ENV: "5000"}, "relay", token=r.token)
        aborted = _run_ext(node, tmp_path, "aborted", dict(hang, **{GD.TIMEOUT_ENV: "20000"}), "aborted")
        short = _run_ext(node, tmp_path, "short", dict(hang, **{GD.TIMEOUT_ENV: "300"}), "short")
        nocfg = _run_ext(node, tmp_path, "nocfg", hang, "short")
    finally:
        mute.close()
        r.close()
        up.close()
    for out in (real, wrong, aborted, short, nocfg):
        assert out["env_left"] == [] and out["token_file_left"] is False
    call, outside, result = [x["r"] for x in real["runs"]]
    assert call is None                                                      # allowed
    assert outside["block"] is True and outside["reason"].startswith("path outside the sandbox")  # getter throws: the guard was still asked
    assert result == {"content": [{"type": "text", "text": "RESULT-BODY"}], "details": {}}
    assert [(c["id"], c["error"]) for c in g.summary()["calls"]] == [("c2", "outside_sandbox"), ("c1", "")]
    assert wrong["runs"][0]["r"]["block"] is True and "HTTP 401" in wrong["runs"][0]["r"]["reason"]   # the relay token does not work here
    (c, ms_c), (res, ms_r) = [(x["r"], x["ms"]) for x in aborted["runs"]]
    assert c["block"] is True and c["reason"].startswith("local_llm guard verdict unavailable; this tool call is not executed: ") and ms_c < 5000
    assert res["isError"] is True and res["content"][0]["text"].startswith("[result withheld: local_llm guard verdict unavailable]")
    assert "RESULT-BODY" not in json.dumps(res) and res["details"] == {} and ms_r < 5000
    (sc, ms_s), = [(x["r"], x["ms"]) for x in short["runs"]]
    assert sc["block"] is True and ("TimeoutError" in sc["reason"] or "AbortError" in sc["reason"]), sc
    assert 250 <= ms_s < 5000, ms_s                                         # it waits exactly the 300ms Python gave, no more, no less
    (nc, ms_n), = [(x["r"], x["ms"]) for x in nocfg["runs"]]
    assert nc["block"] is True and "guard config missing" in nc["reason"] and ms_n < 250


def test_real_pi_bash_sees_neither_the_guard_token_nor_the_shared_tmp(box, tmp_path, monkeypatch):
    """Real Pi 1.4.0, device tier: the model has bash print env -- no guard token in it (neither value nor key name), TMPDIR is private to this round and
    deleted afterwards, node's compile cache is off. Change that turns it red: guard token back in env / extension not deleting keys from process.env / no private TMPDIR / not deleted afterwards."""
    ensure = _installed_pi()
    if ensure is None:
        pytest.skip("pinned Pi not installed on this machine (local-llm pi ensure); skipping the real-Pi extension test")
    made = []
    orig_start = RL.Relay.start

    def spy(self):
        made.append(self)
        return orig_start(self)
    monkeypatch.setattr(RL.Relay, "start", spy)
    up = LS.FakeEngine([_sse_call("c1", "bash", {"command": "env"}), _sse_text("done reading")], caps=LS.caps_dict(tmp_path))
    try:
        out = _run(LS.Kit(keys=(KEY,)).client(up.base_url), box, ensure, tmp_path, tools=GD.TIERS["device"],
                   limits=GD.Limits(tool_output_chars=20000, total_output_chars=40000), deadline_s=120, max_requests=6)
    finally:
        up.close()
    assert out.ok and out.text == "done reading", (out.failure, out.why, out.stats)
    (msg,) = _tool_msgs(up)
    env_text = msg["content"]
    assert made and made[0].guard_token not in env_text and "LOCAL_LLM_GUARD" not in env_text
    tmp = [ln.split("=", 1)[1] for ln in env_text.splitlines() if ln.startswith("TMPDIR=")]
    assert len(tmp) == 1 and os.path.basename(tmp[0].rstrip("/")).startswith(SE.TMP_PREFIX) and not os.path.exists(tmp[0])
    assert "NODE_DISABLE_COMPILE_CACHE=1" in env_text
    assert not os.path.exists(tmp_path / "w" / SE.GUARD_TOKEN_FILE)
