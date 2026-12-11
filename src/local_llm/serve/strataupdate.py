# -*- coding: utf-8 -*-
"""local_llm.serve.strataupdate -- Strata auto-update (`local-llm serve engine-update`; requirement: Strata must stay
current automatically).

What one tick does (all verdicts are pure functions; I/O is injected via `Env`, tests pass a fake):
1. **Installed**: Control = the version currently in effect (`engines.strata_inkling.control_now`: understands both the
   old layout's `<root>/terminal/current` symlink and the new layout's `<root>/components/control/active.json` pointer);
   engine = the newest version in `<root>/components/shapes/<shape>/engine/` (`installed_versions`); model pack = the
   sha256 pinned by the model profile.
2. **Offered**: ask Strata's own updater (`strata update --check --output json`, `check_argv`; it reads the signed feed
   and picks packages for this platform / backend / driver, read-only) -> `offered` + `status` for Control and for this
   host's Inkling engine (`strata_offers`). ⛔ Never judge from the feed directly: the feed's `control.version` may have no
   package for this platform (friday 2026-12-04: 0.1.74.4 only had linux / windows); Strata says `not-in-feed`,
   `strata update` installs nothing, and stopping the engine is wasted
   (pitfall `docs/pitfalls/serve/strata-update-check-is-the-only-offer.md`).
3. **Decide** (`plan` + `strata_gate`): all equal -> nothing; newer with the same major.minor -> auto-upgrade; major.minor
   changed (major version) -> **only ask the owner** (notify once, with the manual upgrade command); a version that failed and
   was rolled back before -> never retried (notified once); Strata itself does not say `available` -> neither upgrade nor ask
   (`not_offered`). Policy: minor versions automatic, major versions ask first. If nothing installed on the Control side can
   be used (pointer at a broken version that Strata will not reinstall / terminal never hands over) -> `broken`, DM only
   (`_mark_unusable_control`).
4. **Auto-upgrade** (`apply`, only with `--apply`): only touch an idle engine (no running / queued requests in the proxy's
   `/healthz`; if it never goes idle, skip this tick) -> notify the owner -> `pm2 stop` the engine -> `strata update --yes` ->
   read Control back (installed but unusable / version went backwards = failed upgrade, roll back immediately;
   `_control_after_update`) -> `pm2 start` the engine -> wait until ready -> **contract smoke test** (`smoke`: thinking off
   really does not think, thinking on does, tool calls, vision, JSON; direct to the engine, request bodies rewritten through
   the proxy's own translation `models.engine_body`) -> pass = notify "upgraded"; fail = **roll back** (point Control back at
   the old version: new layout via the pointer, old layout via the symlink; delete the newly installed engine version) ->
   restart -> smoke again -> notify "upgrade failed, rolled back" (rollback also failing = notify "service down, needs a
   human", rc 1).
5. **Model pack**: Strata swapped the SQ-20 file (the file name / sha256 pinned in its catalog differs from the model
   profile) -> only notify the owner (a new model file = changed model facts; needs re-measuring and a profile update,
   ⛔ never swapped automatically).
State (which versions were asked about / failed) lives in `<root>/install/local-llm-update-state.json` (atomic writes).
⛔ Never prints or sends any key.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from local_llm import engines as EN
from local_llm import models as M
from local_llm._internal import nodebin
from local_llm.engines import strata_inkling as SI
from local_llm._internal.atomicio import write_text_atomic

#: Max runtime of `strata update --check` (seconds; it reads the signed feed and verifies signatures itself).
CHECK_TIMEOUT_S = 180
#: The one status in the updater's `--check` meaning "`strata update` will install this" (Strata
#: `strata_control/updater.py::decide_control`, `shape_engine.py::decide_one`; everything else -- current / not-in-feed /
#: none-for-this-pc ... -- means no install).
STRATA_WILL_INSTALL = "available"
#: After this many consecutive unreadable `strata update --check` ticks (will not run / output unrecognized), DM the owner
#: once (Strata upgrades itself, so its output shape may change).
CHECK_ERROR_LIMIT = 2
#: This host's platform / backend (to recognize engine component directory names; friday = Apple Silicon + Metal).
PLATFORM, BACKEND = "macos-arm64", "metal"
#: How long to wait for the engine to go idle, and how often to look (seconds).
IDLE_WAIT_S, IDLE_POLL_S = 900, 15
#: Max runtime of `strata update` (seconds; ~46MB Control download + ~1MB engine + trial start).
UPDATE_TIMEOUT_S = 1800
#: Max wait for the engine to become ready after a restart (seconds; a cold start reads 19GB of weights).
READY_WAIT_S = 600
#: Timeout per smoke-test request (seconds).
SMOKE_TIMEOUT_S = 180
STATE_FILE = "local-llm-update-state.json"

#: Verdict words (`run`'s `verdict`).
V_CURRENT, V_UPDATED, V_ROLLED_BACK, V_ASKED, V_BUSY, V_FAILED, V_CHECK_ONLY, V_SKIPPED, V_UPDATE_ERROR = (
    "current", "updated", "rolled_back", "asked_owner", "busy", "failed", "update_available", "skipped", "update_error")
#: After `strata update` itself fails (nothing switched) this many times in a row, that version is no longer tried
#: automatically (transient failures like a broken download retry next tick; persistent failure = needs a human).
UPDATE_ERROR_LIMIT = 2
#: Smoke requests that cannot connect / time out (real traffic queued ahead, Strata serves one at a time) = no verdict,
#: not a failure: wait for idle and smoke again, at most this many rounds.
SMOKE_TRIES = 3
#: Two ticks running at once (the cron tick and an owner-run `--allow-major`) would stop the engine under each other and
#: delete each other's fresh installs => one host-local lock.
LOCK_FILE = "local-llm-update.lock"
V_RECOVERED = "recovered"


# ── versions ──────────────────────────────────────────────────────────────────────
#: "0.1.70" / "0.1.70-macos-arm64-metal" -> (0, 1, 70); unrecognized -> None (the only implementation lives in the engine adapter).
parse_version = SI.parse_version


def newer(offered, installed) -> bool:
    a, b = parse_version(offered), parse_version(installed)
    return a is not None and b is not None and a > b


def same_series(offered, installed) -> bool:
    """Same major.minor (a minor version). Unrecognized -> False (treated as major: ask the owner)."""
    a, b = parse_version(offered), parse_version(installed)
    return a is not None and b is not None and a[:2] == b[:2]


def _engine_dir_version(name: str, platform: str = PLATFORM, backend: str = BACKEND) -> Optional[str]:
    """Engine component directory name `<version>-<platform>-<backend>[-<variant>]` (Strata `updater.folder_name`) -> the
    version for this host's kind; a different kind -> None."""
    m = re.fullmatch(r"(\d+(?:\.\d+)*)-%s-%s(?:-[A-Za-z0-9._]+)?" % (re.escape(platform), re.escape(backend)), str(name))
    return m.group(1) if m else None


def installed_versions(dir_names: Sequence[str], platform: str = PLATFORM, backend: str = BACKEND) -> List[str]:
    """Version directory names in the engine component dir (`0.1.70-macos-arm64-metal`) -> versions for this host's kind,
    newest first (pure function)."""
    vs = [v for v in (_engine_dir_version(n, platform, backend) for n in dir_names) if v]
    return sorted(set(vs), key=lambda x: parse_version(x), reverse=True)


def check_argv(strata: str) -> List[str]:
    """Ask Strata's updater "what would `strata update` install": reads the feed only, no download, no install (pure
    function). ⛔ No `--no-control` / `--no-engine`: both must be reported."""
    return [strata, "update", "--check", "--output", "json"]


class CheckUnreadable(ValueError):
    """`strata update --check` failed / output unrecognized = no verdict this tick (⛔ neither "no new version" nor "new version")."""


def parse_check(rc: int, out: str, err: str) -> dict:
    """Result of `strata update --check --output json` -> JSON object (pure function); non-zero rc / not JSON / no
    `control` block -> `CheckUnreadable`."""
    if rc != 0:
        raise CheckUnreadable("strata update --check rc %d: %s" % (rc, (err or out).strip()[-200:]))
    text = (out or "").strip()
    j = None
    for cand in [text] + [ln for ln in reversed(text.splitlines()) if ln.strip().startswith("{")]:
        try:
            j = json.loads(cand)
            break
        except ValueError:
            continue
    if not isinstance(j, dict) or not isinstance(j.get("control"), Mapping) or j.get("ok") is False:
        raise CheckUnreadable("unrecognized strata update --check output (no control block / ok=false): %s" % text[-200:])
    return j


def strata_offers(check: Mapping, shape: str) -> Tuple[Dict[str, Optional[str]], Dict[str, str]]:
    """Strata updater's decision (result of `parse_check`) -> `({"control": offered version, "engine": offered version for
    this host's engine}, {status for the same two})` (pure function).
    `offered` is what Strata picked for this platform (no package for this host -> None); `status` is passed through
    (`STRATA_WILL_INSTALL` = will install). This engine kind missing from `shape_engines` -> `(None, "not-listed")`
    (Strata does not know it = it will not install it)."""
    ctl = check.get("control") or {}
    row = next((r for r in (check.get("shape_engines") or []) if isinstance(r, Mapping) and r.get("shape") == shape), None)
    offers = {"control": ctl.get("offered") or None, "engine": (row or {}).get("offered") or None}
    status = {"control": str(ctl.get("status") or "unknown"), "engine": str((row or {}).get("status") or "not-listed")}
    return offers, status


def strata_gate(steps: Sequence["Step"], status: Mapping[str, str]) -> List["Step"]:
    """Steps to upgrade / ask about that Strata itself does not say it will install (`STRATA_WILL_INSTALL`) -> `not_offered`
    (pure function). Why: "what we read as installed" may differ from what Strata reads (two Control layouts, the pointer);
    then Strata decides -- stopping the engine to run `strata update` would switch nothing."""
    return [dataclasses.replace(s, action="not_offered") if s.action in ("auto", "ask") and status.get(s.part) != STRATA_WILL_INSTALL
            else s for s in steps]


def update_argv(strata: str, steps: Sequence["Step"]) -> List[str]:
    """Command line for `strata update` (pure function): **upgrade only the parts judged auto** -- by default it upgrades
    Control and engine together, and without `--no-control` / `--no-engine` it would also install a major version that needs
    the owner's approval / a version that failed before."""
    acts = {s.part: s.action for s in steps}
    out = [strata, "update", "--yes", "--output", "json"]
    if acts.get("control") != "auto":
        out.append("--no-control")
    if acts.get("engine") != "auto":
        out.append("--no-engine")
    return out


@dataclasses.dataclass(frozen=True)
class Step:
    part: str            # control / engine
    installed: str
    offered: str
    action: str          # none / auto / ask / refused / broken (nothing installed on the Control side is usable: pointer at a
    #                      broken version / terminal does not hand over, `_mark_unusable_control`)
    #                      / not_offered (Strata's updater does not say it will install, `strata_gate`)


def plan(installed: Mapping[str, Optional[str]], offered: Mapping[str, Optional[str]], state: Mapping) -> List[Step]:
    """What to do for each component (pure function). `state["refused"][part]` = versions that failed and were rolled back
    (never retried); unrecognized versions -> ask."""
    out: List[Step] = []
    refused = state.get("refused") or {}
    for part in ("control", "engine"):
        have, want = installed.get(part), offered.get(part)
        if not want or not have:
            out.append(Step(part, str(have or ""), str(want or ""), "ask" if (want and not have) else "none"))
            continue
        if not newer(want, have):
            out.append(Step(part, have, want, "none"))
        elif want in (refused.get(part) or ()):
            out.append(Step(part, have, want, "refused"))
        elif same_series(want, have):
            out.append(Step(part, have, want, "auto"))
        else:
            out.append(Step(part, have, want, "ask"))
    return out


# ── contract smoke test (direct to the engine; request bodies rewritten by the proxy's translation) ──
def smoke_cases() -> List[Tuple[str, dict]]:
    """-> `[(name, caller-shaped request body)]` (pure function; verdicts in `smoke_verdict`)."""
    from local_llm.serve import probe as P  # noqa: PLC0415
    tool = {"type": "function", "function": {"name": "get_weather", "description": "Get current weather for a city.",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}
    vis = P.vision_body("594203", model="x")
    vis.update(enable_thinking=False, temperature=0, stream=False)        # the probe's copy streams; the smoke test reads non-streaming JSON
    vis.pop("stream_options", None)
    return [
        ("think_off", {"messages": [{"role": "user", "content": "What is 17*23? Answer with the number only."}], "max_tokens": 64,
                       "temperature": 0, "enable_thinking": False}),
        ("think_on", {"messages": [{"role": "user", "content": "What is 17*23? Answer with the number only."}], "max_tokens": 1200,
                      "temperature": 0, "enable_thinking": True, "reasoning_effort": "medium"}),
        ("tool_call", {"messages": [{"role": "user", "content": "What's the weather in Lisbon right now?"}], "max_tokens": 200,
                       "temperature": 0, "enable_thinking": False, "tools": [tool]}),
        ("vision", vis),
        ("json", {"messages": [{"role": "user", "content": "Output only this JSON object, no code fence: "
                                                          "{\"ok\": true, \"n\": 3}"}], "max_tokens": 40,
                  "temperature": 0, "enable_thinking": False}),
    ]


def smoke_verdict(name: str, status: Optional[int], msg: Mapping, usage: Mapping) -> str:
    """Result of one smoke case -> "" = pass, otherwise a one-line reason (pure function). `msg` = choices[0].message."""
    if status != 200:
        return "HTTP %s" % status
    text = str(msg.get("content") or "")
    reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
    if name == "think_off":
        if "391" not in text:
            return "answer is not 391: %r" % text[:40]
        if reasoning.strip():
            return "thinking off but reasoning present (%d chars) -- did the thinking switch syntax change?" % len(reasoning)
        return ""
    if name == "think_on":
        return "" if (reasoning.strip() and "391" in text) else "thinking on but no reasoning / wrong answer (%r)" % text[:40]
    if name == "tool_call":
        calls = msg.get("tool_calls") or []
        if not calls:
            return "no tool call"
        f = (calls[0] or {}).get("function") or {}
        try:
            args = json.loads(f.get("arguments") or "{}") if isinstance(f.get("arguments"), str) else (f.get("arguments") or {})
        except ValueError:
            return "tool arguments are not JSON: %r" % str(f.get("arguments"))[:60]
        return "" if f.get("name") == "get_weather" and "lisbon" in str(args.get("city", "")).lower() else "wrong tool call: %r" % f
    if name == "vision":
        from local_llm.serve import probe as P  # noqa: PLC0415
        return "" if P.vision_verdict("594203", text) in ("sees", "partial") else "cannot read the image (%r)" % text[:40]
    if name == "json":
        try:
            return "" if json.loads(text.strip()) == {"ok": True, "n": 3} else "wrong JSON: %r" % text[:60]
        except ValueError:
            return "not JSON: %r" % text[:60]
    return "unknown smoke case %s" % name


# ── state file ───────────────────────────────────────────────────────────────────
def state_path(root: str) -> str:
    return os.path.join(root, "install", STATE_FILE)


def load_state(root: str) -> dict:
    try:
        with open(state_path(root), encoding="utf-8") as fh:
            st = json.load(fh)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(root: str, st: Mapping) -> None:
    os.makedirs(os.path.dirname(state_path(root)), exist_ok=True)
    write_text_atomic(state_path(root), json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


# ── I/O (tests pass a fake) ──────────────────────────────────────────────────────
class Env:
    """External actions one tick needs. The default implementation hits the real pm2 / strata / engine; tests pass a subclass."""

    def __init__(self, deploy):
        self.deploy = deploy

    def listdir(self, path: str) -> List[str]:
        try:
            return sorted(os.listdir(path))
        except OSError:
            return []

    def realpath(self, path: str) -> str:
        return os.path.realpath(path)

    def isdir(self, path: str) -> bool:
        return os.path.isdir(path)

    def isfile(self, path: str) -> bool:
        return os.path.isfile(path)

    def isexec(self, path: str) -> bool:
        return os.access(path, os.X_OK)

    def read_text(self, path: str) -> Optional[str]:
        return SI._Disk.read_text(path)

    def write_text(self, path: str, text: str) -> None:
        write_text_atomic(path, text)

    def run(self, argv: Sequence[str], *, timeout: float, cwd: Optional[str] = None) -> Tuple[int, str, str]:
        try:
            r = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, cwd=cwd, stdin=subprocess.DEVNULL,
                               env=nodebin.node_env(), encoding="utf-8", errors="replace")
            return r.returncode, r.stdout or "", r.stderr or ""
        except subprocess.TimeoutExpired:
            return 124, "", "timed out (%ss)" % timeout
        except OSError as e:
            return 127, "", "%s: %s" % (type(e).__name__, e)

    def pm2(self, *args: str) -> bool:
        rc, _out, _err = self.run([nodebin.find("pm2") or "pm2", *args], timeout=120)
        return rc == 0

    def proxy_queue(self) -> Optional[dict]:
        from local_llm.serve import health as H  # noqa: PLC0415
        got = H.probe_proxy(self.deploy.health_url())
        body = got.get("body") if isinstance(got.get("body"), dict) else {}
        q = body.get("queue")
        return q if isinstance(q, dict) else None

    def engine_ready(self) -> bool:
        from local_llm.serve import bench as B  # noqa: PLC0415
        from local_llm.serve import keys as K  # noqa: PLC0415
        return B.ready(self.deploy.profile.engine, self.deploy.engine_port, K.read_engine_key(self.deploy.key_dir) or "")

    def chat(self, body: dict) -> Tuple[Optional[int], dict, dict]:
        """Send one non-streaming request directly to the engine -> `(status code, choices[0].message, usage)`."""
        import http.client  # noqa: PLC0415
        from local_llm.serve import config as C  # noqa: PLC0415
        from local_llm.serve import keys as K  # noqa: PLC0415
        body = dict(body, stream=False)
        body.pop("stream_options", None)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection(C.ENGINE_HOST, self.deploy.engine_port, timeout=SMOKE_TIMEOUT_S)
        try:
            conn.request("POST", "/v1/chat/completions", body=raw, headers={
                "Content-Type": "application/json", "Content-Length": str(len(raw)),
                "Authorization": "Bearer %s" % (K.read_engine_key(self.deploy.key_dir) or "")})
            r = conn.getresponse()
            data = r.read(4 << 20)
            if r.status != 200:
                return r.status, {}, {}
            j = json.loads(data.decode("utf-8", "replace"))
            ch = (j.get("choices") or [{}])[0]
            return r.status, ch.get("message") or {}, j.get("usage") or {}
        except (OSError, http.client.HTTPException, ValueError):
            return None, {}, {}
        finally:
            conn.close()

    def notify(self, text: str) -> bool:
        cmd = self.deploy.notify_cmd
        if not cmd:
            return False
        fd, path = tempfile.mkstemp(prefix="local-llm-notify-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            rc, _o, _e = self.run([a.replace("{file}", path) for a in cmd], timeout=90)
            return rc == 0
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def now(self) -> float:
        return time.monotonic()


def strata_bin(deploy) -> str:
    return os.path.join(deploy.strata_root, "terminal", "current", "bin", "strata")


def is_active_strata(deploy) -> bool:
    """Is the resident engine Strata (False = the Strata software is only kept up to date in the background; the resident
    engine is never touched and no engine contract smoke test runs)."""
    return deploy.model.strata is not None and deploy.profile.engine in EN.STRATA_ENGINES


def engine_dir(deploy) -> str:
    return os.path.join(deploy.strata_root, "components", "shapes", deploy.model.strata.shape, "engine")


def installed_now(env: Env) -> Dict[str, Optional[str]]:
    """-> `{"control": Control version in effect, "engine": newest installed engine for this host}` (unrecognized / Strata
    not resident -> None). Both Control layouts are understood (`SI.control_now`)."""
    d = env.deploy
    vs = installed_versions(env.listdir(engine_dir(d))) if is_active_strata(d) else []
    return {"control": SI.control_now(d.strata_root, io=env).version, "engine": vs[0] if vs else None}


def strata_check(env: Env) -> dict:
    """Run `check_argv` -> result of `parse_check` (no verdict -> `CheckUnreadable`)."""
    rc, out, err = env.run(check_argv(strata_bin(env.deploy)), timeout=CHECK_TIMEOUT_S)
    return parse_check(rc, out, err)


def catalog_pin(env: Env) -> Optional[dict]:
    """Which file / sha256 the current Strata Control's catalog pins for this model's size (SQ-20) -> `{"file", "sha256"}`;
    cannot tell / Strata not resident -> None."""
    d = env.deploy
    if not is_active_strata(d):
        return None
    b = d.model.strata
    term = SI.control_now(d.strata_root, io=env).dir
    code = ("import json; from strata_control import inkling_family as f; n = f.build_file(%r); p = f.FILES.get(n) or (None, None); "
            "print(json.dumps({'file': n, 'sha256': p[1]}))" % b.size)
    rc, out, _err = env.run([os.path.join(term, "python", "bin", "python3"), "-c", code], timeout=60, cwd=term)
    if rc != 0:
        return None
    try:
        j = json.loads(out.strip().splitlines()[-1])
        return j if isinstance(j, dict) else None
    except (ValueError, IndexError):
        return None


def wait_idle(env: Env, wait_s: float = IDLE_WAIT_S) -> bool:
    """Engine ready and no running / queued generation requests in the proxy = idle (unreadable snapshot = not idle; engine
    still cold-loading = not idle -- the cron app also runs a tick at `pm2 start` time, ⛔ never stop the engine halfway
    through loading). Still not idle after `wait_s` -> False (no action this tick)."""
    t0 = env.now()
    while True:
        q = env.proxy_queue()
        if (q is not None and not q.get("running") and not any((q.get("waiting") or {}).values())
                and env.engine_ready()):
            return True
        if env.now() - t0 >= wait_s:
            return False
        env.sleep(IDLE_POLL_S)


def wait_ready(env: Env, wait_s: float = READY_WAIT_S) -> bool:
    t0 = env.now()
    while not env.engine_ready():
        if env.now() - t0 >= wait_s:
            return False
        env.sleep(5)
    return True


def smoke(env: Env, tries: int = SMOKE_TRIES) -> List[str]:
    """-> the failing cases (empty = all pass). Request bodies are rewritten by the proxy's translation (`models.engine_body`),
    ⛔ no separate set of thinking fields. Cannot connect / timed out (status None) = no verdict (the engine serves one at a
    time and real traffic may be ahead): wait for idle and redo the whole round; only `tries` rounds without a verdict count
    as a failure."""
    d = env.deploy
    unsure: List[str] = []
    for _ in range(max(1, tries)):
        bad, unsure = [], []
        for name, body in smoke_cases():
            b = M.engine_body(d.model.wire, d.model.thinking, dict(body, model=d.served_model()))
            st, msg, usage = env.chat(b)
            if st is None:
                unsure.append(name)
                continue
            why = smoke_verdict(name, st, msg, usage)
            if why:
                bad.append("%s: %s" % (name, why))
        if bad:
            return bad
        if not unsure:
            return []
        wait_idle(env)
    return ["%s: could not connect / timed out for %d rounds in a row (no verdict)" % (", ".join(unsure), max(1, tries))]


def restart_and_check(env: Env) -> List[str]:
    """Start the engine -> wait until ready -> smoke test. -> problem list (empty = good). With Strata on standby (not the
    resident engine) the engine is not touched and [] is returned."""
    d = env.deploy
    if not is_active_strata(d):
        return []
    if not env.pm2("start", d.engine_app):
        return ["pm2 start %s failed" % d.engine_app]
    if not wait_ready(env):
        return ["engine not ready within %ds (pm2 logs %s)" % (READY_WAIT_S, d.engine_app)]
    return smoke(env)


def rollback(env: Env, before: Mapping[str, Optional[str]], after: Mapping[str, Optional[str]], *, control_updated: bool) -> List[str]:
    """Go back to the `before` versions: point the Control symlink back at the old directory, delete the newly installed
    engine version (Strata keeps two versions per engine, so the old one is still there). -> what could not be done
    (empty = fully back).
    `control_updated` = Control was upgraded this tick: even if the read-back version is unchanged but the pointer targets an
    unusable / unreachable version, roll it back too (that was installed this tick);
    ⛔ if Control was not upgraded, do not touch it -- moving an already-broken pointer (only the engine was upgraded and
    the smoke test failed) changes state Strata itself relies on, and the next tick would stop the engine for Control in vain."""
    d = env.deploy
    active = is_active_strata(d)
    errs = []
    if active:
        env.pm2("stop", d.engine_app)
    ctl = SI.control_now(d.strata_root, io=env)
    if before.get("control") and (after.get("control") != before.get("control")
                                  or (control_updated and (ctl.problem or ctl.stuck))):
        errs += _roll_back_control(env, str(before["control"]))
    if active and before.get("engine") and after.get("engine") != before.get("engine"):
        for name in env.listdir(engine_dir(d)):
            v = _engine_dir_version(name)
            if v and newer(v, before["engine"]):
                rc, _o, err = env.run(["rm", "-rf", os.path.join(engine_dir(d), name)], timeout=60)
                if rc != 0:
                    errs.append("cannot delete the newly installed engine %s: %s" % (name, err.strip()[:120]))
    return errs


def _roll_back_control(env: Env, want: str) -> List[str]:
    """Return Control to version `want` (both layouts of `SI.control_now`) -> what could not be done (empty = back, and
    confirmed by read-back).
    - old version under `components/control/<want>/` (new layout: Strata keeps the previous directory on upgrade) -> point
      `active.json` back at it;
    - otherwise the old version is under `terminal/<want>/` (old layout, or the first upgrade under the new layout: the
      as-installed version is still in terminal) -> point the symlink back at it; if the pointer still selects the newer
      version, or targets an unusable / unreachable one (`problem` / `stuck`), move the pointer aside (kept as
      `active.json.rolled-back`), ⛔ otherwise Strata still hands over to the new version."""
    root = env.deploy.strata_root
    ptr = SI.control_pointer_path(root)
    errs: List[str] = []
    in_components = os.path.join(root, "components", "control", want)
    if SI.control_whole(env, in_components):
        try:
            env.write_text(ptr, json.dumps({"version": want, "folder": want}) + "\n")
        except OSError as e:
            errs.append("cannot point the Control pointer %s back at %s: %s" % (ptr, want, e))
    else:
        old = os.path.join(root, "terminal", want)
        if not env.isdir(old):
            return ["old Control %s is gone (neither %s nor %s exists)" % (want, in_components, old)]
        rc, _o, err = env.run(["ln", "-sfn", old, os.path.join(root, "terminal", "current")], timeout=30)
        if rc != 0:
            errs.append("cannot point the Control symlink back at %s: %s" % (old, err.strip()[:120]))
        cur = SI.control_now(root, io=env)
        if cur.layout == "components" or cur.problem or cur.stuck:
            rc, _o, err = env.run(["mv", "-f", ptr, ptr + ".rolled-back"], timeout=30)
            if rc != 0:
                errs.append("cannot move the Control pointer %s aside: %s" % (ptr, err.strip()[:120]))
    now = SI.control_now(root, io=env)
    if not errs and now.version != want:
        errs.append("Control did not return to %s (read back %s)" % (want, now.version))
    elif not errs and (now.problem or now.stuck):
        errs.append("Control is back at %s, but the pointer still targets an unusable version: %s" % (want, now.problem or now.stuck))
    return errs


def _cmd(deploy) -> str:
    return "cd %s && bin/local-llm serve engine-update --config %s" % (deploy.repo_dir, deploy.path)


@contextlib.contextmanager
def update_lock(root: str):
    """Host-local lock (flock; the kernel releases it when the process dies). Not acquired -> `UpdateBusy`."""
    import fcntl  # noqa: PLC0415
    path = os.path.join(root, "install", LOCK_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UpdateBusy("another auto-update tick is running") from None
        yield
    finally:
        os.close(fd)


class UpdateBusy(RuntimeError):
    pass


@contextlib.contextmanager
def _term_raises():
    """Temporarily turn SIGTERM into SystemExit (main thread only): when pm2 stops the cron app, `finally` still runs,
    ⛔ so the engine is never left stopped."""
    import threading  # noqa: PLC0415
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    def _h(_sig, _frm):
        raise SystemExit(128 + signal.SIGTERM)
    prev = signal.signal(signal.SIGTERM, _h)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


def run(deploy, *, apply: bool, allow_major: bool = False, env: Optional[Env] = None) -> dict:
    """One tick. -> `{verdict, steps, installed, offered, strata_status, problems, notified, notify_failed, model_pin}`
    (JSON-serializable)."""
    env = env or Env(deploy)
    out: dict = {"verdict": V_CURRENT, "machine": deploy.machine, "steps": [], "problems": [], "notified": [],
                 "notify_failed": False}
    try:
        with update_lock(deploy.strata_root):
            return _run_locked(deploy, env, out, apply=apply, allow_major=allow_major)
    except UpdateBusy as e:
        out.update(verdict=V_BUSY, problems=[str(e)])
        return out


def _mark_unusable_control(env: Env, steps: List[Step], out: dict, st: dict, say, status: Mapping[str, str]) -> List[Step]:
    """When nothing installed on the Control side can be used by this repo's engine, ⛔ never stop the engine for it (that
    is exactly the old "rc 0 but version unchanged" wasted-stop bug). Two cases (`SI.control_now`):
    - `stuck`: there is a pointer, but the terminal version never hands over (version unreadable / a source tree) =>
      whatever Strata installs under `components/control/` cannot be used;
    - `problem`: the pointer targets an unusable Control. Strata's updater treats the version **written in the pointer** as
      "installed" (not the terminal version this repo reads) => only when it says it will install (`STRATA_WILL_INSTALL`:
      offered is newer than the pointer's) can installing and re-pointing fix it; otherwise stopping the engine switches nothing.
    In both cases the Control step (if it wanted to act) becomes `broken`, the problem goes into `problems`, and the owner is
    DMed once (`asked_broken` recorded only after it was sent); once Control is healthy `asked_broken` is cleared, so the next
    breakage is reported again."""
    d = env.deploy
    ctl = SI.control_now(d.strata_root, io=env)
    why = ctl.stuck or ctl.problem
    if not why:
        if st.pop("asked_broken", None) is not None:
            save_state(d.strata_root, st)
        return steps
    out["problems"].append("Control unusable: %s (this repo's engine is using terminal version %s)" % (why, ctl.version))
    out_steps = []
    for s in steps:
        fixable = not ctl.stuck and s.action in ("auto", "ask") and status.get("control") == STRATA_WILL_INSTALL
        if s.part == "control" and s.action != "none" and not fixable:
            was = s.action
            s = dataclasses.replace(s, action="broken")
            key = ctl.stuck or ctl.claimed or ctl.problem
            if key not in (st.get("asked_broken") or []) and say(
                    "[local_llm · Strata] ⚠ Strata's Control on %s is unusable / cannot switch to a new version: %s. This "
                    "repo's engine is still using terminal version %s; %s => no automatic upgrade (stopping the engine would "
                    "not switch anything). Needs a human to look at %s."
                    % (d.machine, why, ctl.version,
                       "the terminal version does not hand over, so nothing installed can be used" if ctl.stuck else
                       "Strata's offered %s failed before (refused), no more automatic retries"
                       % (s.offered or "—") if was == "refused" else
                       "Strata's updater says %s for Control (offers %s), it will not reinstall the pointer's version"
                       % (status.get("control") or "—", s.offered or "—"),
                       os.path.join(d.strata_root, "terminal") if ctl.stuck else SI.control_pointer_path(d.strata_root))):
                st.setdefault("asked_broken", []).append(key)
                save_state(d.strata_root, st)
        out_steps.append(s)
    return out_steps


def _control_after_update(have: Mapping[str, Optional[str]], after: Mapping[str, Optional[str]], before_ctl: "SI.Control",
                          ctl: "SI.Control", auto: Sequence[Step]) -> List[str]:
    """Read-back after upgrading Control (pure function) -> problem list (empty = good). Strata only runs `--version` on the
    new package and does not check the `serve/server.py` this repo needs (`SI.CONTROL_PARTS`) => the new version may be
    installed yet unusable: then `control_now` falls back to the terminal version with a `problem`, and the read-back version
    may even be older than before -- ⛔ never report "upgraded" (the engine started on the terminal version still passes the
    smoke test and only flips to broken next tick); treat it as a failed upgrade and roll back.
    Only count problems **installed this tick**: a read-back identical to before (`before_ctl`) = Control switched nothing
    (`strata update` did not run through; the pointer was already broken and this tick meant to fix it) => not a failed
    upgrade; take the "did not switch" path (retry next tick, ⛔ do not blacklist the version that never got installed, do not
    move the pointer)."""
    if not any(s.part == "control" for s in auto):
        return []
    if (ctl.problem or ctl.stuck) and ctl != before_ctl:
        return ["upgraded Control unusable: %s" % (ctl.problem or ctl.stuck)]
    if have.get("control") and after.get("control") and newer(have["control"], after["control"]):
        return ["Control version went backwards after upgrade: %s → %s" % (have["control"], after["control"])]
    return []


def _check_unreadable(d, out: dict, st: dict, say, why: str) -> dict:
    """`strata update --check` gave no verdict: this tick is `skipped` and the engine is untouched; after
    `CHECK_ERROR_LIMIT` such ticks in a row -> DM the owner once (only counts as told once actually sent; otherwise retry next
    tick); one readable check resets the counter (`_run_locked`)."""
    out.update(verdict=V_SKIPPED)
    out["problems"].append("cannot reach Strata's updater (%s)" % why[:300])
    n = int(st.get("check_errors") or 0) + 1
    st["check_errors"] = n
    if n >= CHECK_ERROR_LIMIT and not st.get("check_errors_told"):
        if say("[local_llm · Strata] ⚠ Strata's updater on %s unreachable for %d ticks in a row (`strata update --check`): %s. "
               "Cannot tell whether a new version exists => auto-upgrade paused (engine untouched). Needs a human: on %s run %s "
               "--json by hand." % (d.machine, n, why[:300], d.machine, _cmd(d))):
            st["check_errors_told"] = True
    save_state(d.strata_root, st)
    return out


def _run_locked(d, env: Env, out: dict, *, apply: bool, allow_major: bool) -> dict:
    st = load_state(d.strata_root)

    def say(text: str) -> bool:
        if env.notify(text):
            out["notified"].append(text.splitlines()[0])
            return True
        out["notify_failed"] = True
        out["problems"].append("owner not notified (notify_cmd missing or failed): " + text.splitlines()[0][:120])
        return False

    if st.get("in_progress"):
        return _recover(d, env, out, st, say)
    try:
        check = strata_check(env)
    except CheckUnreadable as e:   # offline / Strata's output changed: no verdict this tick => ⛔ never stop the engine; several ticks in a row -> DM once
        return _check_unreadable(d, out, st, say, str(e))
    if [st.pop(k) for k in ("check_errors", "check_errors_told") if k in st]:
        save_state(d.strata_root, st)
    active = is_active_strata(d)
    have = installed_now(env)
    offers, status = strata_offers(check, d.model.strata.shape if active else "")
    steps = plan(have, offers, st)
    if allow_major:
        steps = [dataclasses.replace(s, action="auto") if s.action == "ask" and s.installed else s for s in steps]
    steps = _mark_unusable_control(env, steps, out, st, say, status)
    steps = strata_gate(steps, status)
    out.update(installed=have, offered=offers, strata_status=status, steps=[dataclasses.asdict(s) for s in steps])

    # Model pack: the file pinned in Strata's catalog changed -> ask only (recorded as asked only when the notification
    # succeeds, otherwise ask again next tick; skipped when Strata is not resident)
    pin = catalog_pin(env)
    out["model_pin"] = pin
    if active and pin and pin.get("sha256") and pin.get("sha256") != d.model.strata.sha256 and pin["sha256"] not in (st.get("asked_model") or []):
        if say("[local_llm · Strata] Strata on %s has a new %s model file: %s (sha256 %s...), currently using %s. A new model "
               "file = changed model facts (speed / quality must be re-measured and the model profile updated), ⛔ not "
               "switched automatically -- switching is a development task."
               % (d.machine, d.model.strata.size, pin.get("file"), str(pin["sha256"])[:12], os.path.basename(d.model.strata.model))):
            st.setdefault("asked_model", []).append(pin["sha256"])
            save_state(d.strata_root, st)

    asks = [s for s in steps if s.action == "ask" and s.offered not in ((st.get("asked") or {}).get(s.part) or [])]
    for s in asks:
        if say("[local_llm · Strata] Strata's %s on %s has a major version update: %s → %s (major.minor changed, so asking "
               "first per policy). To upgrade: %s --apply --allow-major (smoke test runs afterwards, automatic rollback on "
               "failure)." % (s.part, d.machine, s.installed or "—", s.offered, _cmd(d))):
            st.setdefault("asked", {}).setdefault(s.part, []).append(s.offered)
            out["verdict"] = V_ASKED
    if asks:
        save_state(d.strata_root, st)
    auto = [s for s in steps if s.action == "auto"]
    if not auto:
        return out
    if not apply:
        out["verdict"] = V_CHECK_ONLY
        return out
    if active and not wait_idle(env):
        out.update(verdict=V_BUSY)
        out["problems"].append("engine kept busy (waited %ds), no upgrade this tick" % IDLE_WAIT_S)
        return out
    what = ", ".join("%s %s → %s" % (s.part, s.installed, s.offered) for s in auto)
    before_ctl = SI.control_now(d.strata_root, io=env)       # Control before the upgrade (read-only; read-back / rollback use it to tell whether Control really changed this tick)
    st["in_progress"] = {"before": have, "what": what, "auto": [dataclasses.asdict(s) for s in auto], "at": int(time.time()),
                         "before_ctl": dataclasses.asdict(before_ctl)}
    save_state(d.strata_root, st)
    started = not active
    with _term_raises():
        try:
            if active:
                env.pm2("stop", d.engine_app)      # stop right after the idle check (no notification in between; a request just admitted is covered by Strata's shutdown drain)
                say("[local_llm · Strata] %s: starting automatic Strata upgrade (%s): engine stopped (~1-2 minutes, callers get "
                    "503 meanwhile); smoke test runs afterwards, automatic rollback on failure." % (d.machine, what))
            else:
                say("[local_llm · Strata] %s: starting background Strata upgrade (%s; resident engine is %s, service not "
                    "stopped); read-back verification afterwards, automatic rollback on failure." % (d.machine, what, d.profile.engine))
            rc, sout, serr = env.run(update_argv(strata_bin(d), steps), timeout=UPDATE_TIMEOUT_S)
            after = installed_now(env)
            out["after"] = after
            if rc != 0:
                out["problems"].append("strata update rc %d: %s" % (rc, (serr or sout).strip()[-300:]))
            bad = _control_after_update(have, after, before_ctl, SI.control_now(d.strata_root, io=env), auto)
            if bad:                                 # installed but unusable
                started = True
                out["problems"] += bad
                return _roll_back_and_report(d, env, out, st, say, have, after, auto, what, bad, before_ctl)
            if after == have:
                # nothing switched (download broke / trial start failed / rc 0 but unchanged): restart as it was, retry next
                # tick; the same version failing UPDATE_ERROR_LIMIT times in a row -> no more automatic retries
                started = True
                probs = restart_and_check(env)
                errs = st.setdefault("update_errors", {})
                for s_ in auto:
                    k = "%s:%s" % (s_.part, s_.offered)
                    errs[k] = int(errs.get(k) or 0) + 1
                    if errs[k] >= UPDATE_ERROR_LIMIT:
                        st.setdefault("refused", {}).setdefault(s_.part, []).append(s_.offered)
                st.pop("in_progress", None)
                save_state(d.strata_root, st)
                out["problems"] += probs
                out["verdict"] = V_UPDATE_ERROR if not probs else V_FAILED
                why = out["problems"][0][:300] if out["problems"] else "rc 0 but version unchanged"
                say("[local_llm · Strata] strata update on %s did not switch (%s): nothing changed, %s. %s"
                    % (d.machine, why,
                       ("resident engine unaffected" if not active else
                        ("engine restarted on the original version, smoke test all passed" if not probs else
                         "engine restarted but the smoke test failed: " + "; ".join(probs)[:300])),
                       "Will retry next tick (no more automatic retries after %d consecutive failures of the same version)."
                       % UPDATE_ERROR_LIMIT if not probs else
                       "Needs a human: on %s run pm2 logs %s --lines 80 --nostream." % (d.machine, d.engine_app)))
                return out
            started = True
            probs = restart_and_check(env) if rc == 0 else ["strata update did not succeed (partially switched)"]
            if not probs:
                st.pop("in_progress", None)
                ue = st.get("update_errors") or {}
                for s_ in auto:                     # upgraded: clear that part's "did not switch" counter (it counts consecutive failures)
                    ue.pop("%s:%s" % (s_.part, s_.offered), None)
                if not ue:
                    st.pop("update_errors", None)
                save_state(d.strata_root, st)
                out["verdict"] = V_UPDATED
                tail = ("engine restarted, smoke test (thinking off / thinking on / tools / vision / JSON) all passed." if active else
                        "read-back confirmed usable (resident engine is %s, service untouched)." % d.profile.engine)
                say("[local_llm · Strata] Strata upgrade succeeded on %s: %s; %s"
                    % (d.machine, ", ".join("%s %s → %s" % (k, have.get(k), after.get(k)) for k in ("control", "engine")
                                            if have.get(k) != after.get(k)), tail))
                return out
            out["problems"] += probs
            return _roll_back_and_report(d, env, out, st, say, have, after, auto, what, probs, before_ctl)
        finally:
            if not started:
                env.pm2("start", d.engine_app)     # interrupted midway (SIGTERM / exception): ⛔ never leave the engine stopped; in_progress stays for next tick's check / rollback


def changed_parts(have: Mapping[str, Optional[str]], after: Mapping[str, Optional[str]], before_ctl: Optional["SI.Control"],
                  now_ctl: "SI.Control") -> set:
    """The parts that **really changed** this tick (pure function): the read-back version changed; for Control also compare
    the whole `control_now` (pointer switched, an unusable version installed -- the read-back version may be unchanged).
    `before_ctl` = None (old interruption markers did not store it) -> Control judged by version only (conservative: ⛔ never
    touch a pointer we cannot judge). ⛔ Never substitute "planned to upgrade" for "really changed": `strata update` may
    install only part; the part that did not install can neither be rolled back (that would move the pointer Strata uses)
    nor blacklisted (that version was never installed)."""
    out = {p for p in ("control", "engine") if have.get(p) != after.get(p)}
    if before_ctl is not None and now_ctl != before_ctl:
        out.add("control")
    return out


def _roll_back_and_report(d, env: Env, out: dict, st: dict, say, have, after, auto, what: str, probs: List[str],
                          before_ctl: Optional["SI.Control"]) -> dict:
    changed = changed_parts(have, after, before_ctl, SI.control_now(d.strata_root, io=env))
    errs = rollback(env, have, after, control_updated="control" in changed)
    probs2 = restart_and_check(env)
    refused_now, retry = [], []
    for s in auto:
        part, offered = (s.part, s.offered) if isinstance(s, Step) else (s["part"], s["offered"])
        if part in changed:
            st.setdefault("refused", {}).setdefault(part, []).append(offered)
            refused_now.append("%s %s" % (part, offered))
            continue
        errs_ = st.setdefault("update_errors", {})       # planned but not installed: same as "did not switch", stop retrying only at the limit
        k = "%s:%s" % (part, offered)
        errs_[k] = int(errs_.get(k) or 0) + 1
        if errs_[k] >= UPDATE_ERROR_LIMIT:
            st.setdefault("refused", {}).setdefault(part, []).append(offered)
            refused_now.append("%s %s" % (part, offered))
        else:
            retry.append("%s %s" % (part, offered))
    tail = "%s%s" % ("No more automatic retries: %s. " % ", ".join(refused_now) if refused_now else "",
                     "Not installed, will retry next tick: %s." % ", ".join(retry) if retry else "")
    st.pop("in_progress", None)
    save_state(d.strata_root, st)
    if not errs and not probs2:
        out["verdict"] = V_ROLLED_BACK
        say("[local_llm · Strata] Strata upgrade on %s (%s) failed verification (post-upgrade read-back / smoke test) and was "
            "rolled back to the original versions; the engine is running and the smoke test all passed. Failures: %s. %s"
            % (d.machine, what, "; ".join(probs)[:600], tail))
    else:
        out["verdict"] = V_FAILED
        out["problems"] += errs + probs2
        say("[local_llm · Strata] ⚠ Strata upgrade on %s (%s) failed verification (post-upgrade read-back / smoke test), and "
            "the rollback also failed: %s. Needs a human: on %s run pm2 logs %s --lines 80 --nostream; "
            "cd %s && bin/local-llm serve check --config %s."
            % (d.machine, what, "; ".join(probs + errs + probs2)[:600], d.machine, d.engine_app, d.repo_dir, d.path))
    return out


def _marker_control(marker: Mapping) -> Optional["SI.Control"]:
    """The "Control before the upgrade" stored in the interruption marker -> `SI.Control`; not stored (old marker) /
    malformed -> None."""
    raw = marker.get("before_ctl")
    try:
        return SI.Control(**raw) if isinstance(raw, dict) else None
    except TypeError:
        return None


def _recover(d, env: Env, out: dict, st: dict, say) -> dict:
    """The previous tick was interrupted between "stop engine -> upgrade -> start" (cron app deleted / restarted by pm2, host
    reboot): start the engine again and smoke-test it; failure with changed versions -> roll back."""
    marker = st.get("in_progress") or {}
    before = marker.get("before") or {}
    now_v = installed_now(env)
    out.update(installed=now_v, recovering=marker)
    before_ctl = _marker_control(marker)
    probs = restart_and_check(env)
    if not is_active_strata(d):
        probs += _control_after_update(before, now_v, before_ctl, SI.control_now(d.strata_root, io=env),
                                       marker.get("auto") or [])
    if not probs:
        st.pop("in_progress", None)
        save_state(d.strata_root, st)
        out["verdict"] = V_RECOVERED
        say("[local_llm · Strata] The previous Strata auto-upgrade on %s (%s) was interrupted; this tick restarted the "
            "engine, now at control %s / engine %s, smoke test all passed."
            % (d.machine, marker.get("what"), now_v.get("control"), now_v.get("engine")))
        return out
    out["problems"] += probs
    if changed_parts(before, now_v, before_ctl, SI.control_now(d.strata_root, io=env)):   # versions changed, or the pointer moved to an unusable version
        return _roll_back_and_report(d, env, out, st, say, before, now_v, marker.get("auto") or [], str(marker.get("what")), probs,
                                     before_ctl)
    st.pop("in_progress", None)
    save_state(d.strata_root, st)
    out["verdict"] = V_FAILED
    say("[local_llm · Strata] ⚠ The previous Strata auto-upgrade on %s was interrupted; versions are unchanged, but the "
        "restarted engine fails the smoke test: %s. Needs a human: on %s run pm2 logs %s --lines 80 --nostream."
        % (d.machine, "; ".join(probs)[:400], d.machine, d.engine_app))
    return out
