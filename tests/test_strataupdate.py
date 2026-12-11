# -*- coding: utf-8 -*-
"""Strata auto-update (`serve/strataupdate.py`): version rules, upgrade / ask only / never retry (`plan`), deferring to
Strata's updater (`strata_gate`), contract smoke-test verdicts, the whole-tick flow (fake Env: `strata update --check` /
pm2 / strata / engine are all stubs, ⛔ no network, no real pm2). Expected values hand-written."""
from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import make_deploy, omlx_deploy_dict, strata_deploy_dict  # noqa: E402
from local_llm.engines import strata_inkling as SI  # noqa: E402
from local_llm.serve import strataupdate as SU  # noqa: E402

#: Fake feed (FakeEnv plays Strata's updater from it to answer `--check`, see `FakeEnv.strata_says`): control `packages` only
#: lists platforms; no `packages` = a package for this host exists.
FEED = {"control": {"version": "0.1.71", "packages": [{"platform": "macos-arm64"}]}, "shape_engines": {"packages": [
    {"shape": "inkling2", "version": "0.1.71", "platform": "macos-arm64", "backend": "metal"},
    {"shape": "inkling2", "version": "0.1.72", "platform": "linux-x86_64", "backend": "cuda"},
    {"shape": "hy4", "version": "0.1.90", "platform": "macos-arm64", "backend": "metal"}]}}


# ═══════════ pure functions ═══════════
def test_versions_parse_compare_and_series():
    """Name the Break: string comparison (0.1.9 > 0.1.70) / major treated as minor / unrecognized versions treated as
    "equal" -> red."""
    assert SU.parse_version("0.1.70-macos-arm64-metal") == (0, 1, 70) and SU.parse_version("v0.2.23") == (0, 2, 23)
    assert SU.parse_version("current") is None
    assert SU.newer("0.1.70", "0.1.9") and not SU.newer("0.1.70", "0.1.70") and not SU.newer("x", "0.1.0")
    assert SU.same_series("0.1.71", "0.1.70") and not SU.same_series("0.2.0", "0.1.70") and not SU.same_series("x", "0.1.0")


def test_installed_versions_pick_this_machine():
    """Strata engine directory names are `<version>-<platform>-<backend>[-<variant>]`. Name the Break: only variant-less
    names accepted / other platforms counted -> red."""
    assert SU.installed_versions(["0.1.9-macos-arm64-metal", "0.1.70-macos-arm64-metal", "0.1.72-macos-arm64-metal-m5",
                                  "0.1.71-linux-x86_64-cuda", "junk"]) == ["0.1.72", "0.1.70", "0.1.9"]


#: Real output of `strata update --check --json` on friday 2026-12-04 (Strata 0.2.25 / Control 0.1.73), irrelevant keys removed.
#: The feed's control.version was 0.1.74.4 then, but its packages were linux-x86_64 / windows-x86_64 only => Strata says
#: control not-in-feed.
FRIDAY_CHECK = {
    "schema_version": 1, "ok": True,
    "engine": {"installed": {"version": "0.1.73"}, "status": "current"},
    "shape_engines": [{"shape": "inkling2", "component": "strata-inkling", "title": "inkling2", "installed": "0.1.73",
                       "offered": "0.1.73", "status": "current", "download_bytes": 0}],
    "control": {"installed": "0.1.73", "offered": None, "status": "not-in-feed", "download_bytes": 0},
    "app": {"installed": None, "offered": "0.2.27", "status": "unknown-installed"},
    "serving": [{"profile": "a running Strata server", "state": "serving"}],
}


def test_strata_offers_read_what_the_strata_updater_says():
    """`strata update --check` output -> offered version + status for both parts. Name the Break: no package for this host
    still counts as "offered" / Strata's generic engine (`engine`) passed off as the Inkling engine / this engine kind missing
    from the list treated as "will install" -> red."""
    assert SU.strata_offers(FRIDAY_CHECK, "inkling2") == ({"control": None, "engine": "0.1.73"},
                                                         {"control": "not-in-feed", "engine": "current"})
    check = {"control": {"installed": "0.1.73", "offered": "0.1.74", "status": "available"},
             "engine": {"offered": {"version": "0.1.90"}, "status": "available"},
             "shape_engines": [{"shape": "hy4", "offered": "0.1.99", "status": "available"},
                               {"shape": "inkling2", "installed": "0.1.73", "offered": "0.1.74", "status": "available"}]}
    assert SU.strata_offers(check, "inkling2") == ({"control": "0.1.74", "engine": "0.1.74"},
                                                  {"control": "available", "engine": "available"})
    assert SU.strata_offers({"control": {}, "shape_engines": []}, "inkling2") == (
        {"control": None, "engine": None}, {"control": "unknown", "engine": "not-listed"})


@pytest.mark.parametrize("rc,out,ok", [
    (0, json.dumps(FRIDAY_CHECK), True),
    (0, "checking the feed…\n" + json.dumps(FRIDAY_CHECK) + "\n", True),       # a human-readable line before it: take the last JSON line
    (2, json.dumps(FRIDAY_CHECK), False),                                        # non-zero rc = no verdict, even if stdout looks fine
    (0, "", False),
    (0, "not json", False),
    (0, json.dumps({"ok": True, "engine": {}}), False),                          # no control block = output shape changed
    (0, json.dumps(dict(FRIDAY_CHECK, ok=False)), False),
])
def test_parse_check_refuses_what_it_cannot_read(rc, out, ok):
    """Name the Break: "no verdict" treated as "no new version" (a Strata upgrade changed the output shape and auto-update
    silently stops forever) or as "new version" -> red."""
    if ok:
        assert SU.parse_check(rc, out, "")["control"]["status"] == "not-in-feed"
    else:
        with pytest.raises(SU.CheckUnreadable):
            SU.parse_check(rc, out, "boom")


def test_check_argv_asks_about_both_parts():
    """Name the Break: asking with --no-control / --no-engine (that part's verdict is lost) / actually installing (no --check) -> red."""
    assert SU.check_argv("/s/bin/strata") == ["/s/bin/strata", "update", "--check", "--output", "json"]


def test_strata_gate_only_lets_through_what_strata_will_install():
    """A step to upgrade / ask about that Strata does not call `available` -> `not_offered`; other actions untouched.
    Name the Break: status ignored -> red."""
    steps = [SU.Step("control", "0.1.73", "0.1.74", "auto"), SU.Step("engine", "0.1.73", "0.2.0", "ask")]
    assert [s.action for s in SU.strata_gate(steps, {"control": "available", "engine": "available"})] == ["auto", "ask"]
    assert [s.action for s in SU.strata_gate(steps, {"control": "current", "engine": "none-for-this-pc"})] == [
        "not_offered", "not_offered"]
    keep = [SU.Step("control", "0.1.70", "0.1.72", "broken"), SU.Step("engine", "0.1.70", "0.1.71", "refused")]
    assert [s.action for s in SU.strata_gate(keep, {})] == ["broken", "refused"]


@pytest.mark.parametrize("have,offer,state,want", [
    ({"control": "0.1.70", "engine": "0.1.70"}, {"control": "0.1.70", "engine": "0.1.70"}, {}, ["none", "none"]),
    ({"control": "0.1.70", "engine": "0.1.70"}, {"control": "0.1.71", "engine": "0.1.71"}, {}, ["auto", "auto"]),
    ({"control": "0.1.70", "engine": "0.1.70"}, {"control": "0.2.0", "engine": "0.1.71"}, {}, ["ask", "auto"]),
    ({"control": "0.1.70", "engine": "0.1.70"}, {"control": "0.1.71", "engine": "0.1.70"},
     {"refused": {"control": ["0.1.71"]}}, ["refused", "none"]),
    ({"control": "0.1.71", "engine": "0.1.70"}, {"control": "0.1.70", "engine": "0.1.70"}, {}, ["none", "none"]),
    ({"control": "0.1.70", "engine": None}, {"control": "0.1.70", "engine": "0.1.70"}, {}, ["none", "ask"]),
])
def test_plan_small_bumps_auto_big_bumps_ask_refused_versions_are_not_retried(have, offer, state, want):
    """Policy: minor versions automatic, major versions ask; a version that failed is never retried. Name the Break: major
    versions also auto-upgrade / a rolled-back version is upgraded again every day / "upgrading" when installed is newer
    than the feed (a downgrade) -> red."""
    assert [s.action for s in SU.plan(have, offer, state)] == want


@pytest.mark.parametrize("name,status,msg,ok", [
    ("think_off", 200, {"content": "391"}, True),
    ("think_off", 200, {"content": "391", "reasoning_content": "17*23 …"}, False),     # still thinking when off = the thinking switch syntax changed
    ("think_on", 200, {"content": "391", "reasoning_content": "17*20=340…"}, True),
    ("think_on", 200, {"content": "391"}, False),
    ("tool_call", 200, {"tool_calls": [{"function": {"name": "get_weather", "arguments": "{\"city\": \"Lisbon\"}"}}]}, True),
    ("tool_call", 200, {"content": "It is sunny."}, False),
    ("tool_call", 200, {"tool_calls": [{"function": {"name": "get_weather", "arguments": "{city"}}]}, False),
    ("vision", 200, {"content": "594203"}, True),
    ("vision", 200, {"content": "I cannot see images"}, False),
    ("json", 200, {"content": '{"ok": true, "n": 3}'}, True),
    ("json", 200, {"content": '```json\n{"ok": true, "n": 3}\n```'}, False),
    ("think_off", 500, {}, False),
])
def test_smoke_verdicts(name, status, msg, ok):
    """Post-upgrade contract smoke test. Name the Break: thinking while off still passes (an upgrade changed the thinking
    field and every thinking-off request gets slow) / no tool call still passes -> red."""
    assert (SU.smoke_verdict(name, status, msg, {}) == "") is ok


# ═══════════ whole tick (fake Env) ═══════════
class FakeEnv(SU.Env):
    def __init__(self, deploy, *, feed=FEED, update_ok=True, smoke_ok=(True,), busy=False, pin=None, check_raw=None,
                 notify_ok=True, update_raises=False, chat_none=0):
        super().__init__(deploy)
        self.feed, self.update_ok, self.smoke_ok, self.busy, self.pin, self.check_raw = (
            feed, update_ok, list(smoke_ok), busy, pin, check_raw)
        self.notify_ok, self.update_raises, self.chat_none = notify_ok, update_raises, chat_none
        self.calls, self.notes, self.t = [], [], 0.0
        self.control, self.engines = "0.1.70", ["0.1.70-macos-arm64-metal"]

    def strata_says(self):
        """Plays Strata's updater (`strataupdate` only trusts its output): installed Control = the version written in the
        pointer (pointer folder non-empty; Strata `updater.py::decide_control`, ⛔ regardless of whether this repo / the
        handover accepts that version), otherwise = the running terminal version; offered = the feed version with a package
        for this host; status available / current / not-in-feed. Same for the engine (none-for-this-pc)."""
        root = self.deploy.strata_root
        try:
            ptr = json.loads(self.read_text(SI.control_pointer_path(root)) or "")
        except ValueError:
            ptr = None
        if (isinstance(ptr, dict) and isinstance(ptr.get("version"), str) and isinstance(ptr.get("folder"), str)
                and SU.Env.listdir(self, os.path.join(root, "components", "control", ptr["folder"]))):
            have_c = ptr["version"]
        else:
            have_c = SI.control_now(root, io=self).version
        fc = self.feed.get("control") or {}
        pk = fc.get("packages")
        off_c = fc.get("version") if pk is None or any(p.get("platform") == SU.PLATFORM for p in pk) else None
        edir = SU.engine_dir(self.deploy) if SU.is_active_strata(self.deploy) else os.path.join(root, "components", "shapes", "inkling2", "engine")
        have_e = (SU.installed_versions(self.listdir(edir)) or [None])[0]
        mine = [p["version"] for p in (self.feed.get("shape_engines") or {}).get("packages") or []
                if p.get("shape") == "inkling2" and p.get("platform") == SU.PLATFORM and p.get("backend") == SU.BACKEND]
        off_e = max(mine, key=SU.parse_version) if mine else None

        def st(off, have, none_word):
            return none_word if not off else ("available" if not have or SU.newer(off, have) else "current")
        return {"ok": True, "control": {"installed": have_c, "offered": off_c, "status": st(off_c, have_c, "not-in-feed")},
                "shape_engines": [{"shape": "inkling2", "installed": have_e, "offered": off_e,
                                   "status": st(off_e, have_e, "none-for-this-pc")}]}

    def listdir(self, path):
        return list(self.engines) if path.endswith(os.path.join("inkling2", "engine")) else []

    def realpath(self, path):
        return os.path.join(os.path.dirname(path), self.control) if path.endswith("current") else path

    def isdir(self, path):
        return os.path.basename(path) in ("0.1.70", "0.1.71")

    def run(self, argv, *, timeout, cwd=None):
        self.calls.append(list(argv))
        if argv[0].endswith(os.path.join("bin", "strata")) and "--check" in argv:
            return self.check_raw if self.check_raw is not None else (0, json.dumps(self.strata_says()), "")
        if argv[0].endswith(os.path.join("bin", "strata")) and "update" in argv:
            if self.update_raises:
                raise SystemExit(143)
            if self.update_ok == "noop":
                return 0, "{}", ""
            if self.update_ok:
                feed_ctl = (self.feed.get("control") or {}).get("version")
                if "--no-control" not in argv:
                    self.control = feed_ctl
                if "--no-engine" not in argv:
                    self.engines = ["0.1.71-macos-arm64-metal", "0.1.70-macos-arm64-metal"]
                return 0, "{}", ""
            return 6, "", "test start failed"
        if argv[0] == "ln":
            self.control = os.path.basename(argv[2])
            return 0, "", ""
        if argv[0] == "rm":
            self.engines = [e for e in self.engines if not argv[2].endswith(e)]
            return 0, "", ""
        if "-c" in argv:
            return (0, json.dumps(self.pin), "") if self.pin else (1, "", "no catalog")
        return 0, "", ""

    def pm2(self, *args):
        self.calls.append(["pm2", *args])
        return True

    def proxy_queue(self):
        return {"running": [{"caller": "gideon"}] if self.busy else [], "waiting": {}}

    def engine_ready(self):
        return True

    def chat(self, body):
        if self.chat_none > 0:
            self.chat_none -= 1
            self.calls.append(["chat", None, None])
            return None, {}, {}
        ok = self.smoke_ok[0] if len(self.smoke_ok) == 1 else self.smoke_ok.pop(0)
        self.calls.append(["chat", body.get("reasoning_effort"), "enable_thinking" in body])
        if not ok:
            return 200, {"content": "nope"}, {}
        if body.get("tools"):
            return 200, {"tool_calls": [{"function": {"name": "get_weather", "arguments": "{\"city\": \"Lisbon\"}"}}]}, {}
        if body.get("reasoning_effort") == "medium":
            return 200, {"content": "391", "reasoning_content": "…"}, {}
        text = body["messages"][-1]["content"]
        if isinstance(text, list):
            return 200, {"content": "594203"}, {}
        return 200, {"content": '{"ok": true, "n": 3}' if "JSON" in text else "391"}, {}

    def notify(self, text):
        if not self.notify_ok:
            return False
        self.notes.append(text)
        return True

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t


@pytest.fixture
def dep(tmp_path):
    return make_deploy(tmp_path, **{k: v for k, v in strata_deploy_dict().items() if k in ("model", "engine_profile", "strata")})


def test_nothing_new_does_nothing_and_says_nothing(dep):
    env = FakeEnv(dep, feed={"control": {"version": "0.1.70"}, "shape_engines": {"packages": [
        {"shape": "inkling2", "version": "0.1.70", "platform": "macos-arm64", "backend": "metal"}]}})
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_CURRENT and env.notes == [] and not any(c[0] == "pm2" for c in env.calls)


def test_check_only_reports_without_touching_the_engine(dep):
    env = FakeEnv(dep)
    out = SU.run(dep, apply=False, env=env)
    assert out["verdict"] == SU.V_CHECK_ONLY and not any(c[0] == "pm2" for c in env.calls) and env.notes == []


def test_small_bump_updates_restarts_smokes_and_reports(dep):
    """Name the Break: upgrade without stopping the engine first / no restart or smoke test afterwards / smoke requests not
    translated like the proxy does (Strata receives top-level enable_thinking) / no notification -> red."""
    env = FakeEnv(dep)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_UPDATED and out["after"] == {"control": "0.1.71", "engine": "0.1.71"}
    order = [c[:2] if c[0] == "pm2" else c[:3] for c in env.calls if c[0] in ("pm2",) or "update" in c]
    assert order == [[SU.strata_bin(dep), "update", "--check"], ["pm2", "stop"], [SU.strata_bin(dep), "update", "--yes"],
                     ["pm2", "start"]]
    chats = [c for c in env.calls if c[0] == "chat"]
    assert len(chats) == 5 and all(c[2] is False for c in chats) and chats[0][1] == "none" and chats[1][1] == "medium"
    assert len(env.notes) == 2 and "starting automatic Strata upgrade" in env.notes[0] and "upgrade succeeded" in env.notes[1]


def test_failed_smoke_rolls_back_and_never_retries_that_version(dep, tmp_path):
    """Smoke test fails after the upgrade -> Control symlink back to the old version, new engine deleted -> restart and
    smoke again -> notify; the version goes into refused and is not upgraded next tick.
    Name the Break: no rollback / rolled back but not recorded (fails once a day) / only Control rolled back, not the engine -> red."""
    env = FakeEnv(dep, smoke_ok=[False, True, True, True, True, True])
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK
    assert (env.control, env.engines) == ("0.1.70", ["0.1.70-macos-arm64-metal"])
    st = SU.load_state(dep.strata_root)
    assert st["refused"] == {"control": ["0.1.71"], "engine": ["0.1.71"]}
    assert "rolled back" in env.notes[-1]
    env2 = FakeEnv(dep)
    out2 = SU.run(dep, apply=True, env=env2)
    assert [s["action"] for s in out2["steps"]] == ["refused", "refused"] and out2["verdict"] == SU.V_CURRENT
    assert not any(c[0] == "pm2" for c in env2.calls)


def test_rollback_that_does_not_come_back_is_loud(dep):
    env = FakeEnv(dep, smoke_ok=[False])
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_FAILED and "rollback also failed" in env.notes[-1] and "pm2 logs" in env.notes[-1]


def test_big_bump_only_asks_once(dep):
    """Name the Break: major versions also auto-upgrade / asked again every day -> red."""
    feed = {"control": {"version": "0.2.0"}, "shape_engines": {"packages": [
        {"shape": "inkling2", "version": "0.1.70", "platform": "macos-arm64", "backend": "metal"}]}}
    env = FakeEnv(dep, feed=feed)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ASKED and len(env.notes) == 1 and "--allow-major" in env.notes[0]
    assert not any(c[0] == "pm2" for c in env.calls)
    env2 = FakeEnv(dep, feed=feed)
    SU.run(dep, apply=True, env=env2)
    assert env2.notes == []


def test_busy_engine_is_left_alone(dep):
    """Name the Break: stops the engine without waiting for idle (kills an in-flight request from a caller) -> red."""
    env = FakeEnv(dep, busy=True)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_BUSY and not any(c[0] == "pm2" for c in env.calls) and env.notes == []


def test_an_engine_still_loading_is_not_idle(dep):
    """The cron app also runs a tick at `pm2 start` time: the engine is still cold-loading (so the proxy has no requests)
    => not idle. Name the Break: only the proxy queue is checked -> red."""
    env = FakeEnv(dep)
    env.engine_ready = lambda: False
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_BUSY and not any(c[0] == "pm2" for c in env.calls)


def test_a_new_model_file_is_reported_once_never_swapped(dep):
    """Strata swapped the SQ-20 file -> only ask the owner (a new file = changed model facts). Name the Break: downloads the
    new file automatically / asks every tick -> red."""
    pin = {"file": "Inkling-2-Mini-SQv3-20.strata", "sha256": "ab" * 32}
    feed = {"control": {"version": "0.1.70"}, "shape_engines": {"packages": [
        {"shape": "inkling2", "version": "0.1.70", "platform": "macos-arm64", "backend": "metal"}]}}
    env = FakeEnv(dep, feed=feed, pin=pin)
    SU.run(dep, apply=True, env=env)
    assert len(env.notes) == 1 and "SQv3-20" in env.notes[0] and "not switched automatically" in env.notes[0]
    assert not any("install" in c for c in env.calls)
    env2 = FakeEnv(dep, feed=feed, pin=pin)
    SU.run(dep, apply=True, env=env2)
    assert env2.notes == []
    same = FakeEnv(dep, feed=feed, pin={"file": "x", "sha256": dep.model.strata.sha256})
    SU.run(dep, apply=True, env=same)
    assert same.notes == []


def test_an_unreadable_strata_check_skips_the_beat_and_speaks_up_once(dep):
    """`strata update --check` fails / output unrecognized = no verdict: the engine is untouched; DM only once after
    `CHECK_ERROR_LIMIT` ticks in a row, and reset once a verdict is possible again.
    Name the Break: carries on without a verdict (stops the engine) / stops silently (Strata upgraded itself, changed its
    output, auto-update never moves again and nobody knows) / DMs every tick -> red."""
    bad = (1, "", "feed: connection refused")
    for i in range(SU.CHECK_ERROR_LIMIT + 1):
        env = FakeEnv(dep, check_raw=bad)
        out = SU.run(dep, apply=True, env=env)
        assert out["verdict"] == SU.V_SKIPPED and "Strata's updater" in out["problems"][0]
        assert [c[:3] for c in env.calls] == [[SU.strata_bin(dep), "update", "--check"]]
        assert len(env.notes) == (1 if i + 1 == SU.CHECK_ERROR_LIMIT else 0)
    assert SU.load_state(dep.strata_root)["check_errors"] == SU.CHECK_ERROR_LIMIT + 1
    env = FakeEnv(dep, check_raw=(0, json.dumps(FRIDAY_CHECK), ""))
    SU.run(dep, apply=False, env=env)
    st = SU.load_state(dep.strata_root)
    assert "check_errors" not in st and "check_errors_told" not in st
    env = FakeEnv(dep, check_raw=bad)
    SU.run(dep, apply=True, env=env)
    assert env.notes == []                                    # after a reset it takes enough consecutive failures again before speaking up


def test_a_control_without_a_package_for_this_machine_does_not_stop_the_engine(dep):
    """Hit on friday 2026-12-04 (v0.8.1): the feed's control.version 0.1.74.4 only had linux / windows packages; this repo
    only looked at the version number -> judged "0.1.73 → 0.1.74.4 auto-upgrade" -> stopped the engine -> `strata update`
    rc 0 installed nothing -> "did not switch", and the next tick stopped it again for the same version. Strata's own
    `--check` says not-in-feed.
    Name the Break: judge from the feed's version number instead of asking Strata -> engine stopped -> red."""
    env = FakeEnv(dep, feed={"control": {"version": "0.1.74.4", "packages": [{"platform": "linux-x86_64"},
                                                                           {"platform": "windows-x86_64"}]},
                             "shape_engines": {"packages": [
                                 {"shape": "inkling2", "version": "0.1.70", "platform": "macos-arm64", "backend": "metal"}]}})
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_CURRENT and [s["action"] for s in out["steps"]] == ["none", "none"]
    assert out["strata_status"] == {"control": "not-in-feed", "engine": "current"}
    assert not any(c[0] == "pm2" for c in env.calls) and env.notes == [] and out["problems"] == []
    assert not any("--yes" in c for c in env.calls)


def test_the_friday_check_verbatim_does_nothing(dep):
    """Same incident, with the real `--check` output from friday (this repo reads control / engine as 0.1.73).
    Name the Break: same as above -> red."""
    env = FakeEnv(dep, check_raw=(0, json.dumps(FRIDAY_CHECK), ""))
    env.control, env.engines = "0.1.73", ["0.1.73-macos-arm64-metal", "0.1.72-macos-arm64-metal"]
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_CURRENT and out["installed"] == {"control": "0.1.73", "engine": "0.1.73"}
    assert not any(c[0] == "pm2" for c in env.calls) and env.notes == []


def test_when_strata_reads_the_installed_version_differently_strata_wins(dep):
    """What this repo reads as "installed" is older than what Strata reads (different rules: layout, pointer, incomplete
    directories...) -> this repo judges auto / ask by version number, Strata says current. `strata update` installs only by
    Strata's own judgement => stopping the engine switches nothing. Name the Break: `strata_gate` ignores Strata's status ->
    engine stopped / owner asked in vain -> red."""
    check = {"ok": True, "control": {"installed": "0.1.74", "offered": "0.1.74", "status": "current"},
             "shape_engines": [{"shape": "inkling2", "installed": "0.2.0", "offered": "0.2.0", "status": "current"}]}
    env = FakeEnv(dep, check_raw=(0, json.dumps(check), ""))
    out = SU.run(dep, apply=True, env=env)
    assert [s["action"] for s in out["steps"]] == ["not_offered", "not_offered"] and out["verdict"] == SU.V_CURRENT
    assert not any(c[0] == "pm2" for c in env.calls) and env.notes == []



def test_an_update_that_changed_nothing_is_retried_then_given_up(dep):
    """`strata update` itself failed and switched nothing (offline / broken download) -> restart the engine, retry next
    tick; only two consecutive failures of the same version stop retries.
    Name the Break: one transient failure marks the version "failed" forever / failing every tick keeps retrying and
    notifying forever -> red."""
    env = FakeEnv(dep, update_ok=False)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_UPDATE_ERROR and (env.control, env.engines) == ("0.1.70", ["0.1.70-macos-arm64-metal"])
    assert ["pm2", "start", "t-engine"] in env.calls and "retry next tick" in env.notes[-1]
    assert SU.load_state(dep.strata_root).get("refused") is None
    env2 = FakeEnv(dep, update_ok=False)
    SU.run(dep, apply=True, env=env2)
    assert SU.load_state(dep.strata_root)["refused"] == {"control": ["0.1.71"], "engine": ["0.1.71"]}
    env3 = FakeEnv(dep)
    out3 = SU.run(dep, apply=True, env=env3)
    assert out3["verdict"] == SU.V_CURRENT and not any(c[0] == "pm2" for c in env3.calls)



def test_update_argv_only_updates_the_auto_parts(dep):
    """`strata update` upgrades Control and engine together by default. Name the Break: no --no-control / --no-engine -> a
    major version needing the owner's approval / a version that failed before gets installed along with a minor bump -> red."""
    b = SU.strata_bin(dep)
    mk = lambda c, e: [SU.Step("control", "0.1.70", "x", c), SU.Step("engine", "0.1.70", "y", e)]
    assert SU.update_argv(b, mk("auto", "auto")) == [b, "update", "--yes", "--output", "json"]
    assert SU.update_argv(b, mk("ask", "auto")) == [b, "update", "--yes", "--output", "json", "--no-control"]
    assert SU.update_argv(b, mk("auto", "refused")) == [b, "update", "--yes", "--output", "json", "--no-engine"]


def test_a_minor_engine_bump_next_to_a_major_control_bump_leaves_control_alone(dep):
    feed = {"control": {"version": "0.2.0"}, "shape_engines": {"packages": [
        {"shape": "inkling2", "version": "0.1.71", "platform": "macos-arm64", "backend": "metal"}]}}
    env = FakeEnv(dep, feed=feed)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_UPDATED and out["after"] == {"control": "0.1.70", "engine": "0.1.71"}
    assert any("major version" in n for n in env.notes) and any("--no-control" in c for c in env.calls if "update" in c)


def test_an_update_that_exits_zero_but_changes_nothing_is_an_update_error(dep):
    """Name the Break: rc 0 reported as "upgraded" (version unchanged; stops the engine and sends "upgraded" every tick) -> red."""
    env = FakeEnv(dep, update_ok="noop")
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_UPDATE_ERROR and "did not switch" in env.notes[-1]


def test_a_failed_notification_is_not_recorded_as_asked(dep):
    """Name the Break: recorded as "asked" although the DM was not sent (the owner never learns of the major version) /
    exit code still 0 -> red."""
    feed = {"control": {"version": "0.2.0"}, "shape_engines": {"packages": [
        {"shape": "inkling2", "version": "0.1.70", "platform": "macos-arm64", "backend": "metal"}]}}
    env = FakeEnv(dep, feed=feed, notify_ok=False)
    out = SU.run(dep, apply=True, env=env)
    assert out["notify_failed"] is True and out["verdict"] != SU.V_ASKED
    assert not (SU.load_state(dep.strata_root).get("asked") or {}).get("control")
    env2 = FakeEnv(dep, feed=feed)
    assert SU.run(dep, apply=True, env=env2)["verdict"] == SU.V_ASKED and len(env2.notes) == 1


def test_two_beats_at_once_do_not_both_update(dep):
    """The cron tick collides with an owner-run `--allow-major`. Name the Break: no lock -> both stop the engine and one
    deletes the version the other just installed -> red."""
    env = FakeEnv(dep)
    with SU.update_lock(dep.strata_root):
        out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_BUSY and env.calls == []


def test_an_interrupted_update_restarts_the_engine_and_the_next_beat_checks_it(dep):
    """The tick is killed halfway through `strata update` (pm2 deletes / restarts the cron app). Name the Break: the engine
    stays stopped (the next tick waits forever for "ready" and nobody knows) / the next tick assumes all is fine without a
    smoke test -> red."""
    env = FakeEnv(dep, update_raises=True)
    with pytest.raises(SystemExit):
        SU.run(dep, apply=True, env=env)
    assert env.calls[-1] == ["pm2", "start", "t-engine"]
    assert SU.load_state(dep.strata_root).get("in_progress")
    env2 = FakeEnv(dep)
    out = SU.run(dep, apply=True, env=env2)
    assert out["verdict"] == SU.V_RECOVERED and "was interrupted" in env2.notes[-1]
    assert not SU.load_state(dep.strata_root).get("in_progress")


def test_smoke_that_cannot_reach_the_engine_waits_and_retries_instead_of_rolling_back(dep):
    """The engine serves one request at a time and real traffic is ahead of the smoke test -> smoke requests time out
    (status None) = no verdict. Name the Break: treated as a failure -> a good upgrade gets rolled back and recorded in
    refused -> red."""
    env = FakeEnv(dep, chat_none=2)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_UPDATED
    assert SU.load_state(dep.strata_root).get("refused") is None



def test_smoke_cases_are_all_non_streaming():
    """The smoke test reads non-streaming JSON. Hit on the real engine after the 2026-11-29 switch: the vision case reused
    `probe.vision_body` (streaming), got SSE back and could not parse it -> "no verdict" for three rounds -> a good upgrade
    would be rolled back. Name the Break: any smoke request carries stream=True -> red."""
    cases = SU.smoke_cases()
    assert [n for n, _b in cases] == ["think_off", "think_on", "tool_call", "vision", "json"]
    assert [n for n, b in cases if b.get("stream") or "stream_options" in b] == []


# ═══════════ new layout (from Strata 0.2.24 / Control 0.1.72): a real directory tree, not stubs ═══════════
def _mkcontrol(root, ver, *, pointer=True):
    c = os.path.join(root, "components", "control", ver)
    for rel in ("python/bin/python3", "strata.py", "serve/server.py", "strata_control/__init__.py", "VERSION"):
        os.makedirs(os.path.dirname(os.path.join(c, rel)), exist_ok=True)
        with open(os.path.join(c, rel), "w") as fh:
            fh.write(ver + "\n" if rel == "VERSION" else "")
    os.chmod(os.path.join(c, "python", "bin", "python3"), 0o755)
    if pointer:
        with open(os.path.join(root, "components", "control", "active.json"), "w") as fh:
            json.dump({"version": ver, "folder": ver, "sha256": "cd" * 32}, fh)


def _friday_tree(root, *, controls=("0.1.72",), engines=("0.1.70", "0.1.72")):
    """friday as of 2026-12-02: `terminal/` only has the as-installed 0.1.70 + `current`; Control lives in
    `components/control/<version>/` + `active.json`; the Inkling engine in `components/shapes/inkling2/engine/` (the
    neighboring `components/engine/` is Strata's generic engine, not this kind)."""
    term = os.path.join(root, "terminal", "0.1.70")
    os.makedirs(os.path.join(term, "bin"))
    with open(os.path.join(term, "VERSION"), "w") as fh:
        fh.write("0.1.70\n")
    os.symlink(term, os.path.join(root, "terminal", "current"))
    for v in controls:
        _mkcontrol(root, v)
    for v in engines:
        os.makedirs(os.path.join(root, "components", "shapes", "inkling2", "engine", "%s-macos-arm64-metal" % v))
    os.makedirs(os.path.join(root, "components", "engine", "0.1.72-macos-arm64-metal"))


class DiskEnv(FakeEnv):
    """feed / pm2 / engine requests are still stubs; Strata's directory is a real tree in tmp (real file reads, ln / mv / rm
    really run). `strata update` installs per the new layout: the new Control goes into `components/control/<version>/` and
    the pointer is updated, ⛔ `terminal/` is untouched."""

    def listdir(self, path):
        return SU.Env.listdir(self, path)

    def realpath(self, path):
        return SU.Env.realpath(self, path)

    def isdir(self, path):
        return SU.Env.isdir(self, path)

    layout, ln_noop, drop_previous = "components", False, False   # old layout: `strata update` swaps terminal/current; rollback ln fakes success; previous version deleted after upgrade
    new_control_unusable = False   # the new Control lacks `serve/server.py` (Strata only runs --version on new packages)
    update_fails = False           # `strata update` failed (rc 6), nothing installed
    control_install_fails = False  # `strata update` only installed the engine; the Control part failed (rc 6)

    def run(self, argv, *, timeout, cwd=None):
        root = self.deploy.strata_root
        if argv[0] == "ln" and self.ln_noop:
            self.calls.append(list(argv))
            return 0, "", ""
        if argv[0].endswith(os.path.join("bin", "strata")) and "--check" in argv:
            return FakeEnv.run(self, argv, timeout=timeout, cwd=cwd)
        if argv[0].endswith(os.path.join("bin", "strata")) and "update" in argv:
            self.calls.append(list(argv))
            if self.update_fails:
                return 6, "", "download interrupted"
            if self.control_install_fails and "--no-engine" not in argv:
                v = self.feed["shape_engines"]["packages"][0]["version"]
                os.makedirs(os.path.join(SU.engine_dir(self.deploy), "%s-macos-arm64-metal" % v), exist_ok=True)
                return 6, "", "control: signature check failed"
            if "--no-control" not in argv and self.layout == "terminal":
                v = self.feed["control"]["version"]
                os.makedirs(os.path.join(root, "terminal", v))
                with open(os.path.join(root, "terminal", v, "VERSION"), "w") as fh:
                    fh.write(v + "\n")
                os.unlink(os.path.join(root, "terminal", "current"))
                os.symlink(os.path.join(root, "terminal", v), os.path.join(root, "terminal", "current"))
            elif "--no-control" not in argv:
                before = SI.control_now(root)
                _mkcontrol(root, self.feed["control"]["version"])
                if self.new_control_unusable:
                    os.unlink(os.path.join(root, "components", "control", self.feed["control"]["version"], "serve", "server.py"))
                if self.drop_previous and before.layout == "components":
                    import shutil  # noqa: PLC0415
                    shutil.rmtree(before.dir)
            if "--no-engine" not in argv:
                v = self.feed["shape_engines"]["packages"][0]["version"]
                os.makedirs(os.path.join(SU.engine_dir(self.deploy), "%s-macos-arm64-metal" % v), exist_ok=True)
            return 0, "{}", ""
        if "-c" in argv:
            self.calls.append(list(argv))
            return 1, "", "no catalog"
        self.calls.append(list(argv))
        return SU.Env.run(self, argv, timeout=timeout, cwd=cwd)


def _feed(ctl, eng):
    return {"control": {"version": ctl}, "shape_engines": {"packages": [
        {"shape": "inkling2", "version": eng, "platform": "macos-arm64", "backend": "metal"}]}}


def test_new_layout_already_current_does_not_stop_the_engine(dep):
    """Hit on friday 2026-12-02: after the upgrade Control lived in `components/control/0.1.72/` (pointer `active.json`);
    the old code read `terminal/current` and got 0.1.70 back -> judged "rc 0 but version unchanged", stopped the engine
    for 1-2 minutes every tick and then reported "did not switch" (three times: 04:20 / 11:16 / 16:20), cron exit code 1.
    Name the Break: Control version read only from `terminal/current` -> installed read as 0.1.70, engine stopped -> red."""
    _friday_tree(dep.strata_root)
    SU.save_state(dep.strata_root, {"refused": {"control": ["0.1.72"]}, "update_errors": {"control:0.1.72": 2}})
    assert SU.installed_now(SU.Env(dep)) == {"control": "0.1.72", "engine": "0.1.72"}
    env = DiskEnv(dep, feed=_feed("0.1.72", "0.1.72"))
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_CURRENT and out["installed"] == {"control": "0.1.72", "engine": "0.1.72"}
    assert [s["action"] for s in out["steps"]] == ["none", "none"]
    assert not any(c[0] == "pm2" for c in env.calls) and env.notes == [] and out["problems"] == []
    cat = [c for c in env.calls if "-c" in c]
    assert cat and cat[0][0] == os.path.join(dep.strata_root, "components", "control", "0.1.72", "python", "bin", "python3")


@pytest.mark.parametrize("smoke_ok,verdict,control_after", [
    ((True,), SU.V_UPDATED, "0.1.73"),
    ([False, True, True, True, True, True], SU.V_ROLLED_BACK, "0.1.72"),
])
def test_new_layout_update_is_seen_and_rollback_points_the_pointer_back(dep, smoke_ok, verdict, control_after):
    """Upgrading Control under the new layout: the new version is read back (no more false "did not switch"); smoke test
    fails -> pointer back to the previous directory (Strata keeps it).
    Name the Break: new version not read / rollback edits the `terminal/current` symlink instead (pointer unchanged, Strata
    still hands over to the broken version) -> red."""
    _friday_tree(dep.strata_root)
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"), smoke_ok=smoke_ok)
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == verdict and out["after"] == {"control": "0.1.73", "engine": "0.1.72"}
    assert SU.installed_now(SU.Env(dep))["control"] == control_after
    assert os.path.realpath(os.path.join(dep.strata_root, "terminal", "current")).endswith("0.1.70")


def test_first_update_into_the_new_layout_rolls_back_to_the_terminal(dep):
    """At install time only `terminal/0.1.70` exists; the first Control upgrade enters the new layout (pointer ->
    `components/control/0.1.71/`). Smoke test fails -> back to the terminal version: the pointer is moved aside (kept as
    `.rolled-back`). Name the Break: only the symlink changed (it already pointed at 0.1.70), pointer untouched -> read-back
    still 0.1.71 -> red."""
    _friday_tree(dep.strata_root, controls=(), engines=("0.1.70",))
    env = DiskEnv(dep, feed=_feed("0.1.71", "0.1.70"), smoke_ok=[False, True, True, True, True, True])
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK and out["after"]["control"] == "0.1.71"
    assert SU.installed_now(SU.Env(dep))["control"] == "0.1.70"
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert not os.path.exists(ptr) and os.path.exists(ptr + ".rolled-back")


def test_old_layout_rollback_relinks_the_terminal_and_leaves_no_pointer_behind(dep):
    """Old layout (`strata update` swaps the terminal/current symlink) rolled back on a real tree: the symlink points back at
    the old version, and with no pointer nothing is moved.
    Name the Break: rollback always moves the pointer (no pointer -> mv fails -> a good rollback reported as failed) /
    symlink not pointed back -> red."""
    _friday_tree(dep.strata_root, controls=(), engines=("0.1.70",))
    env = DiskEnv(dep, feed=_feed("0.1.71", "0.1.70"), smoke_ok=[False, True, True, True, True, True])
    env.layout = "terminal"
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK and out["after"]["control"] == "0.1.71"
    assert os.path.realpath(os.path.join(dep.strata_root, "terminal", "current")).endswith(os.path.join("terminal", "0.1.70"))
    assert SU.installed_now(SU.Env(dep))["control"] == "0.1.70"
    assert not any("pointer" in p or "did not return to" in p for p in out["problems"])


def test_a_rollback_that_does_not_read_back_is_loud(dep):
    """The rollback "succeeded" but the read-back is not the old version (here ln pretends rc 0 without acting) -> must
    not report "rolled back".
    Name the Break: no read-back confirmation -> reports "rolled back, smoke test all passed" while still on the failed
    version -> red."""
    _friday_tree(dep.strata_root, controls=(), engines=("0.1.70",))
    env = DiskEnv(dep, feed=_feed("0.1.71", "0.1.70"), smoke_ok=[False, True, True, True, True, True])
    env.layout, env.ln_noop = "terminal", True
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_FAILED and any("did not return to 0.1.70" in p for p in out["problems"])
    assert "rollback also failed" in env.notes[-1]


def test_a_rollback_whose_previous_control_is_gone_is_loud(dep):
    """Under the new layout the previous directory is gone (cleaned up) -> say clearly that we cannot go back, ⛔ never
    report "rolled back". Name the Break: a missing old version still counts as a successful rollback -> red."""
    _friday_tree(dep.strata_root)
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"), smoke_ok=[False])
    env.drop_previous = True
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_FAILED and any("old Control 0.1.72 is gone" in p for p in out["problems"])


def test_an_unusable_control_behind_the_pointer_does_not_stop_the_engine(dep):
    """The pointer targets 0.1.72 but that version lacks `serve/server.py`: Strata does not hand over and `strata update`
    treats it as "installed" and will not reinstall => stopping the engine to upgrade switches nothing. The Control step is
    `broken`, DM once; when the feed has a newer version, auto-upgrade proceeds as usual (that can fix it).
    Name the Break: still judged auto and the engine stopped (again "rc 0 but version unchanged") / DM every tick -> red."""
    _friday_tree(dep.strata_root)
    os.unlink(os.path.join(dep.strata_root, "components", "control", "0.1.72", "serve", "server.py"))
    env = DiskEnv(dep, feed=_feed("0.1.72", "0.1.72"))
    out = SU.run(dep, apply=True, env=env)
    assert out["installed"]["control"] == "0.1.70" and [s["action"] for s in out["steps"]] == ["broken", "none"]
    assert not any(c[0] == "pm2" for c in env.calls) and len(env.notes) == 1 and "unusable" in env.notes[0]
    assert any("Control unusable" in p for p in out["problems"])
    env2 = DiskEnv(dep, feed=_feed("0.1.72", "0.1.72"))
    SU.run(dep, apply=True, env=env2)
    assert env2.notes == []
    env3 = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"))
    out3 = SU.run(dep, apply=False, env=env3)
    assert [s["action"] for s in out3["steps"]] == ["auto", "none"] and out3["verdict"] == SU.V_CHECK_ONLY


def _break_control(root, how):
    """Break the pointer's 0.1.72 in `_friday_tree` in several ways (each `problem` branch of `SI.control_now`)."""
    c = os.path.join(root, "components", "control", "0.1.72")
    ptr = os.path.join(root, "components", "control", "active.json")
    if how == "incomplete":
        os.unlink(os.path.join(c, "serve", "server.py"))
    elif how == "not-executable":
        os.chmod(os.path.join(c, "python", "bin", "python3"), 0o644)
    elif how == "unreadable-version":
        with open(os.path.join(c, "VERSION"), "w") as fh:
            fh.write("latest\n")
        with open(ptr, "w") as fh:
            json.dump({"version": "latest", "folder": "0.1.72"}, fh)
    elif how == "escapes":
        with open(ptr, "w") as fh:
            json.dump({"version": "0.1.99", "folder": ".."}, fh)
    else:
        raise AssertionError(how)


@pytest.mark.parametrize("how", ["incomplete", "not-executable", "unreadable-version", "escapes"])
def test_every_kind_of_unusable_control_is_broken_and_leaves_the_engine_alone(dep, how):
    """Every kind of `problem` in `SI.control_now` (missing part / interpreter not executable / version unreadable /
    escapes the directory) must end in `broken`: Strata's updater treats the pointer's version as "installed" and says
    current, so stopping the engine switches nothing. Name the Break: any problem branch removed (control_now treats it as
    fine and falls back to terminal) -> this repo judges auto from terminal 0.1.70, Strata installs nothing -> the step
    becomes not_offered and the owner never learns Control is broken -> red."""
    _friday_tree(dep.strata_root)
    _break_control(dep.strata_root, how)
    env = DiskEnv(dep, feed=_feed("0.1.72", "0.1.72"))
    out = SU.run(dep, apply=True, env=env)
    assert [s["action"] for s in out["steps"]] == ["broken", "none"] and out["installed"]["control"] == "0.1.70"
    assert not any(c[0] == "pm2" for c in env.calls) and len(env.notes) == 1 and "unusable" in env.notes[0]
    assert any(p.startswith("Control unusable") for p in out["problems"])


@pytest.mark.parametrize("how", ["no-version", "source-tree"])
def test_a_terminal_that_never_hands_over_does_not_stop_the_engine(dep, how):
    """There is a pointer, but the terminal version never hands over (VERSION unreadable / a source tree): Strata's updater
    says 0.1.73 available based on pointer 0.1.72, this repo judges auto from terminal; `strata update` really installs 0.1.73
    into components and moves the pointer, yet both this repo and Strata's engine keep running the terminal version =>
    read-back unchanged, engine stopped in vain (two ticks in a row).
    Name the Break: "terminal does not hand over" (`Control.stuck`) not recognized / Strata's available followed despite
    stuck -> engine stopped -> red."""
    _friday_tree(dep.strata_root)
    term = os.path.join(dep.strata_root, "terminal", "0.1.70")
    if how == "no-version":
        os.unlink(os.path.join(term, "VERSION"))
    else:
        os.makedirs(os.path.join(term, ".git"))
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"))
    out = SU.run(dep, apply=True, env=env)
    assert out["strata_status"]["control"] == "available"
    assert [s["action"] for s in out["steps"]] == ["broken", "none"]
    assert not any(c[0] == "pm2" for c in env.calls) and not any("--yes" in c for c in env.calls)
    assert len(env.notes) == 1 and "does not hand over" in env.notes[0]


@pytest.mark.parametrize("controls,before", [(("0.1.72",), "0.1.72"), ((), "0.1.70")])
def test_an_update_whose_new_control_is_unusable_is_rolled_back_not_reported_as_updated(dep, controls, before):
    """Strata only runs `--version` on the new package and never checks the `serve/server.py` this repo needs: the new
    Control is installed yet unusable -> `control_now` falls back to terminal 0.1.70 (with a problem).
    Before: the engine started on the terminal version passed the smoke test -> reported "upgraded" (even with Control going
    backwards 0.1.72 -> 0.1.70) and only flipped to broken next tick; on the first upgrade into the new layout the read-back
    was "unchanged" -> treated as "did not switch" and the engine was stopped again next tick. Now: a problem in the
    read-back = failed upgrade -> roll back (pointer restored / moved aside), recorded in refused.
    Name the Break: `Control.problem` ignored after the upgrade -> reports "upgraded" / takes the "did not switch" path -> red."""
    _friday_tree(dep.strata_root, controls=controls, engines=("0.1.72",))
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"))
    env.new_control_unusable = True
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK and any("upgraded Control unusable" in p for p in out["problems"])
    assert not any("upgrade succeeded" in n for n in env.notes) and "rolled back" in env.notes[-1]
    now = SI.control_now(dep.strata_root)
    assert (now.version, now.problem) == (before, None)
    assert SU.load_state(dep.strata_root)["refused"] == {"control": ["0.1.73"]}
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert os.path.exists(ptr + ".rolled-back") is (not controls)


def test_control_after_update_judges_the_readback():
    """Read-back verdict after upgrading Control (pure function). Name the Break: problem ignored / a version going
    backwards counts as upgraded / Control blamed although it was not upgraded / a read-back problem that existed before
    the upgrade (nothing installed this tick) blamed on the new version -> red."""
    auto_c, auto_e = [SU.Step("control", "0.1.72", "0.1.73", "auto")], [SU.Step("engine", "0.1.72", "0.1.73", "auto")]
    was = SI.Control("/c/0.1.72", "0.1.72", "components")
    ok = SI.Control("/c/0.1.73", "0.1.73", "components")
    bad = SI.Control("/t/0.1.70", "0.1.70", "terminal", problem="Control 0.1.73 incomplete", claimed="0.1.73")
    stuck = SI.Control("/t/0.1.70", "0.1.70", "terminal", stuck="terminal version's VERSION unreadable")
    have, after = {"control": "0.1.72"}, {"control": "0.1.73"}
    assert SU._control_after_update(have, after, was, ok, auto_c) == []
    assert SU._control_after_update(have, {"control": "0.1.70"}, was, bad, auto_c) == ["upgraded Control unusable: Control 0.1.73 incomplete"]
    assert SU._control_after_update(have, {"control": "0.1.70"}, was, stuck, auto_c) == [
        "upgraded Control unusable: terminal version's VERSION unreadable"]
    assert SU._control_after_update(have, {"control": "0.1.70"}, was, SI.Control("/t", "0.1.70", "terminal"), auto_c) == [
        "Control version went backwards after upgrade: 0.1.72 → 0.1.70"]
    assert SU._control_after_update(have, {"control": "0.1.70"}, was, bad, auto_e) == []
    assert SU._control_after_update({"control": "0.1.70"}, {"control": "0.1.70"}, bad, bad, auto_c) == []


def test_a_repaired_control_is_forgotten_so_the_next_breakage_is_reported_again(dep):
    """`asked_broken` used to never clear: when the same version broke again after a repair (or the pointer moved to a
    broken version with the same name), the owner never heard about it.
    Name the Break: `asked_broken` not cleared once Control is healthy -> no DM for the second breakage -> red."""
    _friday_tree(dep.strata_root)
    server = os.path.join(dep.strata_root, "components", "control", "0.1.72", "serve", "server.py")
    os.unlink(server)
    env = DiskEnv(dep, feed=_feed("0.1.72", "0.1.72"))
    SU.run(dep, apply=True, env=env)
    assert len(env.notes) == 1 and SU.load_state(dep.strata_root)["asked_broken"]
    open(server, "w").close()
    SU.run(dep, apply=True, env=DiskEnv(dep, feed=_feed("0.1.72", "0.1.72")))
    assert "asked_broken" not in SU.load_state(dep.strata_root)
    os.unlink(server)
    env3 = DiskEnv(dep, feed=_feed("0.1.72", "0.1.72"))
    SU.run(dep, apply=True, env=env3)
    assert len(env3.notes) == 1 and "unusable" in env3.notes[0]


def test_an_engine_only_rollback_leaves_a_broken_control_pointer_where_it_was(dep):
    """The pointer already targets a broken 0.1.72 (Control step `broken`); this tick only upgraded the engine and the smoke
    test failed -> roll back only the engine.
    Name the Break: rollback sees a problem in the read-back and rolls back Control too, moving the pointer -> what Strata
    considers "installed" becomes terminal 0.1.70, next tick says Control available and this repo stops the engine for it
    (reinstalling the same broken copy), and the owner's `strata` CLI is silently downgraded to 0.1.70 -> red."""
    _friday_tree(dep.strata_root, engines=("0.1.72",))
    _break_control(dep.strata_root, "incomplete")
    env = DiskEnv(dep, feed=_feed("0.1.72", "0.1.73"), smoke_ok=[False, True, True, True, True, True])
    out = SU.run(dep, apply=True, env=env)
    assert [s["action"] for s in out["steps"]] == ["broken", "auto"] and out["verdict"] == SU.V_ROLLED_BACK
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert json.load(open(ptr))["folder"] == "0.1.72" and not os.path.exists(ptr + ".rolled-back")
    assert SU.load_state(dep.strata_root)["refused"] == {"engine": ["0.1.73"]}
    assert SU.installed_versions(os.listdir(SU.engine_dir(dep))) == ["0.1.72"]


def test_a_failed_repair_of_a_broken_control_is_retried_not_refused(dep):
    """The pointer targets a broken 0.1.72, Strata says 0.1.73 available (which can fix it) -> auto; `strata update` failed
    this time (broken download, nothing installed). The read-back problem is the same one as before the upgrade.
    Name the Break: the old problem counted as "newly installed 0.1.73 unusable" -> rollback, pointer moved, 0.1.73 (never
    installed) blacklisted -> red.
    Correct path: the "did not switch" branch -- restart as it was, retry next tick, nothing in refused, pointer untouched."""
    _friday_tree(dep.strata_root)
    _break_control(dep.strata_root, "incomplete")
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"))
    env.update_fails = True
    out = SU.run(dep, apply=True, env=env)
    assert [s["action"] for s in out["steps"]] == ["auto", "none"] and out["verdict"] == SU.V_UPDATE_ERROR
    assert SU.load_state(dep.strata_root).get("refused") is None and "retry next tick" in env.notes[-1]
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert json.load(open(ptr))["folder"] == "0.1.72" and not os.path.exists(ptr + ".rolled-back")


def test_a_partial_update_only_rolls_back_and_refuses_what_actually_changed(dep):
    """The pointer targets a broken 0.1.72; Strata says Control 0.1.73 and engine 0.1.73 are both available -> both auto;
    `strata update` only installed the engine, Control failed (rc 6).
    Name the Break: roll back / blacklist by "planned to upgrade" -> moves the pointer Strata uses and permanently blacklists
    Control 0.1.73 that never got installed (blocking the very version that could fix Control) -> red.
    Correct path: roll back and blacklist only the engine that really changed; Control gets one `update_errors` count (same
    as "did not switch", stop retrying only at the limit)."""
    _friday_tree(dep.strata_root, engines=("0.1.72",))
    _break_control(dep.strata_root, "incomplete")
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.73"))
    env.control_install_fails = True
    out = SU.run(dep, apply=True, env=env)
    assert [s["action"] for s in out["steps"]] == ["auto", "auto"] and out["verdict"] == SU.V_ROLLED_BACK
    st = SU.load_state(dep.strata_root)
    assert st["refused"] == {"engine": ["0.1.73"]} and st["update_errors"] == {"control:0.1.73": 1}
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert json.load(open(ptr))["folder"] == "0.1.72" and not os.path.exists(ptr + ".rolled-back")
    assert SU.installed_versions(os.listdir(SU.engine_dir(dep))) == ["0.1.72"]
    assert "No more automatic retries: engine 0.1.73" in env.notes[-1] and "will retry next tick: control 0.1.73" in env.notes[-1]


@pytest.mark.parametrize("marker_has_control", [True, False])
def test_recovering_an_interrupted_update_only_touches_what_actually_changed(dep, marker_has_control):
    """The previous tick was interrupted (the marker planned Control + engine) and only the engine actually changed; the
    restarted engine fails the smoke test -> roll back. The pointer already targets a broken 0.1.72.
    Old markers (written before 0.8.3) did not store the pre-upgrade Control -> judged by version only, again without
    touching the pointer.
    Name the Break: `_recover` rolls back / blacklists Control per the marker's plan -> pointer moved, Control that never
    installed blacklisted -> red."""
    _friday_tree(dep.strata_root, engines=("0.1.72",))
    _break_control(dep.strata_root, "incomplete")
    marker = {"before": {"control": "0.1.70", "engine": "0.1.72"}, "what": "control 0.1.70 → 0.1.73, engine 0.1.72 → 0.1.73",
              "auto": [{"part": "control", "installed": "0.1.70", "offered": "0.1.73", "action": "auto"},
                       {"part": "engine", "installed": "0.1.72", "offered": "0.1.73", "action": "auto"}], "at": 0}
    if marker_has_control:
        import dataclasses  # noqa: PLC0415
        marker["before_ctl"] = dataclasses.asdict(SI.control_now(dep.strata_root))
    SU.save_state(dep.strata_root, {"in_progress": marker})
    os.makedirs(os.path.join(SU.engine_dir(dep), "0.1.73-macos-arm64-metal"))
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.73"), smoke_ok=[False, True, True, True, True, True])
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK
    st = SU.load_state(dep.strata_root)
    assert st["refused"] == {"engine": ["0.1.73"]} and st["update_errors"] == {"control:0.1.73": 1}
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert json.load(open(ptr))["folder"] == "0.1.72" and not os.path.exists(ptr + ".rolled-back")


def test_changed_parts_reads_what_happened_not_what_was_planned():
    """Name the Break: Control treated as unchanged because the version did not change (the pointer moved to an unusable
    version while the read-back is still the terminal version) / guessing when an old marker has no Control -> red."""
    was = SI.Control("/t/0.1.70", "0.1.70", "terminal")
    broke = SI.Control("/t/0.1.70", "0.1.70", "terminal", problem="Control 0.1.73 incomplete", claimed="0.1.73")
    same = {"control": "0.1.70", "engine": "0.1.72"}
    assert SU.changed_parts(same, same, was, was) == set()
    assert SU.changed_parts(same, same, was, broke) == {"control"}
    assert SU.changed_parts(same, dict(same, engine="0.1.73"), was, was) == {"engine"}
    assert SU.changed_parts(same, same, None, broke) == set()
    assert SU.changed_parts(same, dict(same, control="0.1.73"), None, was) == {"control"}


def test_a_broken_control_whose_fix_was_refused_says_so(dep):
    """The pointer is broken and Strata would install the offered 0.1.73, but that version failed before (refused) ->
    `broken`; the DM must say "failed before, no more automatic retries".
    Name the Break: it says "Strata will not reinstall" (the opposite of the truth: this repo refused it) -> red."""
    _friday_tree(dep.strata_root)
    _break_control(dep.strata_root, "incomplete")
    SU.save_state(dep.strata_root, {"refused": {"control": ["0.1.73"]}})
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"))
    out = SU.run(dep, apply=True, env=env)
    assert [s["action"] for s in out["steps"]] == ["broken", "none"] and not any(c[0] == "pm2" for c in env.calls)
    assert len(env.notes) == 1 and "failed before" in env.notes[0] and "will not reinstall" not in env.notes[0]


def test_recovering_an_interrupted_install_of_an_unusable_control_rolls_the_pointer_back(dep):
    """The previous tick was interrupted during the first upgrade into the new layout: the pointer already targets the newly
    installed 0.1.73, which lacks `serve/server.py` -> read-back is still terminal 0.1.70 (version "unchanged"). The restarted
    engine fails the smoke test -> rollback must move the pointer aside and blacklist 0.1.73. The verdict uses the
    "pre-upgrade Control" stored in the marker (`before_ctl`).
    Name the Break: `_recover` ignores the marker's Control (judges by version only) -> the pointer stays on the broken
    version and 0.1.73 is installed again next tick -> red."""
    import dataclasses  # noqa: PLC0415
    _friday_tree(dep.strata_root, controls=(), engines=("0.1.72",))
    marker = {"before": {"control": "0.1.70", "engine": "0.1.72"}, "what": "control 0.1.70 → 0.1.73",
              "auto": [{"part": "control", "installed": "0.1.70", "offered": "0.1.73", "action": "auto"}], "at": 0,
              "before_ctl": dataclasses.asdict(SI.control_now(dep.strata_root))}
    SU.save_state(dep.strata_root, {"in_progress": marker})
    _mkcontrol(dep.strata_root, "0.1.73")
    os.unlink(os.path.join(dep.strata_root, "components", "control", "0.1.73", "serve", "server.py"))
    env = DiskEnv(dep, feed=_feed("0.1.73", "0.1.72"), smoke_ok=[False, True, True, True, True, True])
    out = SU.run(dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK and SU.load_state(dep.strata_root)["refused"] == {"control": ["0.1.73"]}
    ptr = os.path.join(dep.strata_root, "components", "control", "active.json")
    assert not os.path.exists(ptr) and os.path.exists(ptr + ".rolled-back")
    now = SI.control_now(dep.strata_root)
    assert (now.version, now.problem) == ("0.1.70", None)


def test_a_success_clears_that_versions_update_error_count(dep):
    """"Stop retrying only after `UPDATE_ERROR_LIMIT` consecutive failures": one success in between must clear that
    version's count.
    Name the Break: success does not clear the count -> it becomes cumulative, and a few sporadic outages add up to
    blacklisting a perfectly good new version -> red."""
    SU.save_state(dep.strata_root, {"update_errors": {"control:0.1.71": 1, "engine:0.1.71": 1, "control:0.1.69": 1}})
    out = SU.run(dep, apply=True, env=FakeEnv(dep))
    assert out["verdict"] == SU.V_UPDATED
    assert SU.load_state(dep.strata_root)["update_errors"] == {"control:0.1.69": 1}


# ═══════════ standby Strata (with oMLX resident, only update Control in the background, never touch the resident engine) ═══════════
@pytest.fixture
def standby_dep(tmp_path):
    raw = omlx_deploy_dict(with_strata=True)
    return make_deploy(tmp_path, **{k: raw[k] for k in ("model", "engine_profile", "venv", "omlx", "strata")})


def test_standby_strata_updates_control_without_touching_the_resident_engine(standby_dep):
    """Resident switched to oMLX, with the `strata` block kept for background updates:
    only the Control update runs (`--no-engine`), **no idle wait, no pm2 stop/start, no resident-engine smoke test**; done
    once read-back confirms it is usable.
    Name the Break: standby mode also runs `pm2 stop`/`start` on the resident oMLX / also calls `proxy_queue` or `chat` /
    does not pass `--no-engine` -> red."""
    env = FakeEnv(standby_dep, busy=True)
    out = SU.run(standby_dep, apply=True, env=env)
    assert out["verdict"] == SU.V_UPDATED
    assert out["installed"] == {"control": "0.1.70", "engine": None}
    assert out["after"] == {"control": "0.1.71", "engine": None}
    assert not any(c[0] == "pm2" for c in env.calls)
    assert not any(c[0] == "chat" for c in env.calls)
    upd = [c for c in env.calls if "update" in c and "--check" not in c]
    assert len(upd) == 1 and "--no-engine" in upd[0] and "--no-control" not in upd[0]
    assert len(env.notes) == 2 and "service not stopped" in env.notes[0] and "service untouched" in env.notes[1]


def test_standby_strata_rollback_never_stops_the_resident_engine(standby_dep):
    """Standby Strata upgrades into a broken Control (active.json points at a directory lacking `serve/server.py`) -> move
    the pointer aside and blacklist that version, but **never stop pm2**.
    Name the Break: the standby rollback calls `pm2 stop` on the resident oMLX / standby mode does not check Control
    usability -> red."""
    _friday_tree(standby_dep.strata_root, controls=(), engines=("0.1.72",))
    env = DiskEnv(standby_dep, feed=_feed("0.1.73", "0.1.72"))
    env.new_control_unusable = True
    out = SU.run(standby_dep, apply=True, env=env)
    assert out["verdict"] == SU.V_ROLLED_BACK
    assert not any(c[0] == "pm2" for c in env.calls)
    assert SU.load_state(standby_dep.strata_root)["refused"] == {"control": ["0.1.73"]}
    assert SI.control_now(standby_dep.strata_root).version == "0.1.70"
