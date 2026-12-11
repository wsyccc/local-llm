# -*- coding: utf-8 -*-
"""local_llm.agent.pi.guard -- the **criteria** of the device-tier Pi tool loop: tool whitelist, directory sandbox, output limits (pure functions + one thread-safe per-round ledger).

Before Pi runs any tool and after each tool finishes, this package's Pi extension (`guard_ext.ts`, forward-only, every failure = "block") POSTs the call / result to
the local relay (`relay.Relay(guard=…)`), which asks this module. Design doc `docs/design/pi-loop.md`; entry point `agent/pi/loop.py::run`.

## Criteria (all here)
- **Whitelist**: only names in `policy.tools` (Pi's `--tools` only enables those too; checked again here -- never trust the name the model picked).
- **Total limit**: once the chars already returned to the model this round + reservations for allowed calls still in flight reach `limits.total_output_chars`, later tool calls
  are **not executed at all** (blocked; the reason tells the model to answer from what it has) -- don't run commands whose output can no longer be seen. Parallel batches too (`Guard` reserves per call):
  when the budget is only filled by reservations from the same batch (not actually used up) the block kind is `total_output_reserved` and the reason says "call again once the results are back", never "limit reached".
- **Directory sandbox**: tools with a path (`PATH_FIELDS`) resolve the path **by Pi's own rules** (`pi_resolve`: Unicode spaces -> plain spaces, strip one leading `@`,
  expand only `~` / `~/` (joined like node `path.join`), reject every `file://`, relative paths join onto cwd, `..` folded literally), then check the real path (following symlinks): read tools must land in
  cwd + add_dirs, write tools must land in cwd. When `read` cannot find the file Pi falls back to the first existing variant (`pi_read_target`); that is what gets checked.
  Arguments not an object, read / write / edit without a path, a NUL or lone surrogate in the path (U+D800-DFFF: Python encodes it as raw bytes via surrogateescape,
  node as U+FFFD, so the two would open different files) -> blocked as bad input (never let through as cwd).
  Why Pi's rules: Pi strips the `@` when reading `@/etc/passwd`; judged as a plain relative path it would land inside cwd = fence bypassed
  (pitfall card `docs/pitfalls/agent/pi-strips-at-prefix-before-resolving-paths.md`).
- **bash is not path-fenced**: Gideon's current device-tier semantics -- the command runs in cwd and what it can read/write depends on the command itself; the control is "is bash on the whitelist".
- **Per-call limit**: each tool result body is cut to `min(limits.tool_output_chars, this call's reservation + free budget at settle time)`; `bash` keeps the tail (errors / exit code come last), others keep the head;
  a cut result states the original length, how much was kept and which limit applied (`clip_text`). Image parts are not counted and pass through; once the total is reached they become a one-line note.
- **Scrubbing** (optional `scrub`, the caller's function -- where Gideon currently plugs in `creds.scrub`): each result body goes through it before clipping and before the model; if it raises, the result is withheld
  (body replaced with a note, images dropped, booked as failure) -- a failed scrub never lets the original through.
- **Bookkeeping** (`Guard.summary`): one row per block / per result `{name, ok, error, chars, kept, cut}` (never arguments or result bodies).
- **Verdict budget** (`ANSWER_BUDGET_S`, counted from when the relay receives the request): the extension waits at most `EXT_TIMEOUT_S` for a verdict and blocks / withholds on its own otherwise. If the guard
  has not decided within the budget (slow caller scrub, path on a hung mount, …) it also books "block / withhold" (`BLOCK_TIMEOUT`) and answers that way --
  never book success while the model sees "withheld". The budget is clearly shorter than the extension timeout; the margin absorbs local delivery and thread scheduling.

## Extension env protocol (Python is the single source; the extension only reads these keys -- never duplicate numbers in the .ts)
- `URL_ENV` = guard URL (`relay.Relay.guard_url`); `TIMEOUT_ENV` = verdict timeout (ms, `EXT_TIMEOUT_S`); unreadable = missing config, always "block".
- `TOKEN_FILE_ENV` = the 0600 file holding the guard token (`relay.Relay.guard_token`, **not the same** token the relay issues to Pi for model requests).
  The token never goes into any env: when Pi starts bash the env is `process.env` read live, and a process's initial env is readable on Linux via `/proc/<pid>/environ`.
  The extension reads the file on load, deletes it immediately and removes these keys from `process.env` (bash children get nothing;
  pitfall card `docs/pitfalls/agent/pi-bash-inherits-process-env-so-extension-secrets-go-in-a-file.md`).
"""
from __future__ import annotations

import dataclasses
import os
import re
import threading
import time
import unicodedata
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

#: This package's Pi extension (forward-only; the criteria live in this module). Shipped with the package (`pyproject.toml` package-data).
EXTENSION_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guard_ext.ts")
#: Env keys the extension reads (see "Extension env protocol" in the module docstring).
URL_ENV = "LOCAL_LLM_GUARD_URL"
TOKEN_FILE_ENV = "LOCAL_LLM_GUARD_TOKEN_FILE"
TIMEOUT_ENV = "LOCAL_LLM_GUARD_TIMEOUT_MS"
#: Max time the extension waits for one verdict (seconds; passed to the extension via `TIMEOUT_ENV`).
EXT_TIMEOUT_S = 30
#: The guard's budget for one verdict (seconds, from when the relay receives the request; past it, book and answer "block / withhold"). Must be clearly shorter than `EXT_TIMEOUT_S`.
ANSWER_BUDGET_S = 20

READ, WRITE = "read", "write"
#: Tools with a path -> (path field, read / write). Field missing or empty = cwd (Pi's ls / grep / find default to cwd). Argument names follow Pi 1.4.0's tool definitions.
PATH_FIELDS: Dict[str, Tuple[str, str]] = {"read": ("path", READ), "ls": ("path", READ), "grep": ("path", READ),
                                           "find": ("path", READ), "write": ("path", WRITE), "edit": ("path", WRITE)}
#: Tools whose path field may be omitted (= cwd); read / write / edit without a path = bad input, blocked (never let through as cwd).
OPTIONAL_PATH_TOOLS = ("ls", "grep", "find")
#: Every tool this layer knows (Pi built-ins; whitelists can only pick from these).
KNOWN_TOOLS = tuple(PATH_FIELDS) + ("bash",)
#: Tier -> whitelist (mirrors Gideon `qwen_tools.BY_TIER` read / write / device; the search tier only has web_search and goes through `agent.websearch.run`
#: (since v0.4.0), not Pi).
TIERS: Dict[str, Tuple[str, ...]] = {
    "read": ("read", "ls", "grep", "find"),
    "write": ("read", "ls", "grep", "find", "write", "edit"),
    "device": ("read", "ls", "grep", "find", "write", "edit", "bash"),
}
#: Tools whose results keep the tail when clipped.
TAIL_TOOLS = ("bash",)

#: Block kinds (the `error` of a ledger row).
BLOCK_NOT_ALLOWED = "not_allowed"
BLOCK_OUTSIDE = "outside_sandbox"
BLOCK_TOTAL = "total_output_limit"
BLOCK_RESERVED = "total_output_reserved"      # earlier allowed calls in this batch reserved the remaining budget (not actually used; calling again after the results return may work)
BLOCK_BAD_INPUT = "bad_input"
BLOCK_TIMEOUT = "guard_timeout"               # the guard did not decide within ANSWER_BUDGET_S: call blocked / result withheld (used for both tool calls and results)
#: Why a result was cut (the `cut` of a ledger row).
CUT_TOOL = "tool"
CUT_TOTAL = "total"

#: Unicode spaces Pi turns into plain spaces (mirrors Pi `utils/paths.js::UNICODE_SPACES`).
_UNICODE_SPACES = re.compile("[  -   　]")
_AMPM = re.compile(r" (AM|PM)\.", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class Limits:
    """Output limits (both required, no defaults: how large is the caller's decision)."""
    tool_output_chars: int        # max chars of a single tool result returned to the model
    total_output_chars: int       # max chars of all tool results this round combined (once reached, no more tools run)

    def __post_init__(self) -> None:
        for name in ("tool_output_chars", "total_output_chars"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise ValueError("%s must be a positive integer, got %r" % (name, v))
        if self.total_output_chars < self.tool_output_chars:
            raise ValueError("total_output_chars (%d) must not be smaller than tool_output_chars (%d)"
                             % (self.total_output_chars, self.tool_output_chars))


@dataclasses.dataclass(frozen=True)
class Policy:
    tools: Tuple[str, ...]            # whitelist
    cwd: str                          # real path
    read_roots: Tuple[str, ...]       # cwd + add_dirs (real paths)
    write_roots: Tuple[str, ...]      # cwd only
    limits: Limits


def make_policy(*, tools: Sequence[str], cwd: str, add_dirs: Sequence[str], limits: Limits) -> Policy:
    """Caller input -> this round's fence (programming errors = ValueError: empty whitelist / unknown or duplicate names; missing directory; wrong limits type)."""
    if isinstance(tools, str):
        raise ValueError("tools must be a list of tool names (e.g. guard.TIERS['device']), not the string %r" % tools)
    names = tuple(tools)
    if not names:
        raise ValueError("tools must not be empty (if you want no tools just use client.chat; Pi treats an empty whitelist as everything enabled)")
    bad = [n for n in names if n not in KNOWN_TOOLS]
    if bad:
        raise ValueError("unknown tool(s) %s (only %s are known)" % (", ".join(map(repr, bad)), ", ".join(KNOWN_TOOLS)))
    if len(set(names)) != len(names):
        raise ValueError("duplicate names in tools: %r" % (names,))
    if not isinstance(limits, Limits):
        raise ValueError("limits must be a guard.Limits")
    if isinstance(add_dirs, str):
        raise ValueError("add_dirs must be a list of directories, not the string %r" % add_dirs)
    dirs = []
    for d in [cwd, *add_dirs]:
        if not isinstance(d, str) or not d or not os.path.isdir(d):
            raise ValueError("directory does not exist: %r (cwd / add_dirs must be existing directories)" % (d,))
        dirs.append(os.path.realpath(d))
    return Policy(tools=names, cwd=dirs[0], read_roots=tuple(dict.fromkeys(dirs)), write_roots=(dirs[0],),
                  limits=limits)


def pi_normalize(raw: str, home: str) -> Optional[str]:
    """The steps Pi takes before resolving a path (pure; mirrors Pi 1.4.0 `utils/paths.js::normalizePath` with the tool options normalizeUnicodeSpaces +
    stripAtPrefix + `~` expansion). `~/x` is joined like node `path.join` (an absolute tail still goes under home).
    Leading `file://` -> None (always blocked as outside): Pi parses it with WHATWG `fileURLToPath` (backslashes, percent escapes, trailing whitespace / control chars, …);
    an incomplete copy of those rules would check one path and open another (a review on 2026-11-01 showed `file://<cwd>/a` followed by a backslash-written `..` segment reaching /etc)."""
    s = _UNICODE_SPACES.sub(" ", raw)
    if s.startswith("@"):
        s = s[1:]
    if s == "~" or s.startswith("~/"):
        if not home:                              # HOME is empty: unclear how Pi would join it -> reject
            return None
        return home if s == "~" else os.path.normpath(home + "/" + s[2:])
    if s.startswith("file://"):
        return None
    return s


def pi_resolve(raw: str, cwd: str, home: str) -> Optional[str]:
    """The path Pi would open (pure, literal: no symlink following; `..` folded literally, like node `path.resolve`)."""
    s = pi_normalize(raw, home)
    if s is None:
        return None
    p = os.path.normpath(s if os.path.isabs(s) else os.path.join(cwd, s))
    return "/" + p.lstrip("/") if p.startswith("//") else p          # node folds a leading // into /


def pi_read_variants(path: str) -> List[str]:
    """Candidate paths for `read`, in the order Pi tries them (pure; mirrors `core/tools/path-utils.js::resolveReadPath`): original, macOS screenshot-name narrow space
    before AM/PM, NFD, curly quotes, NFD + curly quotes (deduplicated, order kept)."""
    nfd = unicodedata.normalize("NFD", path)
    out = [path, _AMPM.sub(" \\1.", path), nfd, path.replace("'", "’"), nfd.replace("'", "’")]
    return list(dict.fromkeys(out))


def pi_read_target(path: str) -> str:
    """Which one `read` actually opens (like Pi: the original if it exists; else the first **existing** variant; none exist = original)."""
    cands = pi_read_variants(path)
    if os.path.exists(path):
        return path
    return next((c for c in cands[1:] if os.path.exists(c)), path)


def inside(path: str, roots: Sequence[str]) -> bool:
    """Whether the real path of `path` (following symlinks; missing parts taken literally) lies inside one of the roots (roots are already real paths)."""
    rp = os.path.realpath(path)
    return any(rp == r or rp.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def call_verdict(policy: Policy, tool: str, args: Any, room_chars: int, home: str,
                 reserved_chars: int = 0) -> Tuple[str, str]:
    """Whether to allow one tool call (pure apart from checking whether the path exists) -> `("", "")` allow / `(block kind, reason shown to the model)`. `room_chars` = how much of the
    round total is neither used nor reserved; `reserved_chars` = the part reserved by allowed calls whose results are not back yet (`Guard`). Rules in the module docstring."""
    if tool not in policy.tools:
        return BLOCK_NOT_ALLOWED, "tool %s is not on this round's whitelist (only %s are enabled)" % (tool, ", ".join(policy.tools))
    if room_chars <= 0:
        if room_chars + reserved_chars > 0:
            return BLOCK_RESERVED, ("not executed: earlier tool calls in this batch have reserved the rest of this round's output budget. "
                                    "Once their results come back, call again if still needed")
        return BLOCK_TOTAL, ("this round's total tool output has reached the limit of %d chars: no more tools will run; answer from the results you already have"
                             % policy.limits.total_output_chars)
    spec = PATH_FIELDS.get(tool)
    if spec is None:
        return "", ""
    if not isinstance(args, Mapping):
        return BLOCK_BAD_INPUT, "arguments must be a JSON object"
    field, mode = spec
    raw = args.get(field)
    if raw is None or raw == "":
        if tool not in OPTIONAL_PATH_TOOLS:
            return BLOCK_BAD_INPUT, "missing argument %s" % field
        raw = "."
    if not isinstance(raw, str):
        return BLOCK_BAD_INPUT, "argument %s must be a string path" % field
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw):
        return BLOCK_BAD_INPUT, "argument %s contains a lone surrogate; not a valid path" % field
    roots = policy.write_roots if mode == WRITE else policy.read_roots
    try:
        target = pi_resolve(raw, policy.cwd, home)
        if target is not None and tool == "read":
            target = pi_read_target(target)
        ok = target is not None and inside(target, roots)
    except ValueError as e:                       # e.g. a NUL in the path: rejected by the os layer
        return BLOCK_BAD_INPUT, "argument %s is not a valid path (%s)" % (field, e)
    if not ok:
        return BLOCK_OUTSIDE, "path outside the sandbox: %s (%s; %s is only allowed in %s)" % (
            raw, "file:// paths are not accepted" if target is None else "resolves to %s" % os.path.realpath(target),
            "writing" if mode == WRITE else "reading", ", ".join(roots))
    return "", ""


def clip_text(text: str, limit: int, *, tail: bool, why: str) -> str:
    """Clip to `limit` chars and say so (pure; unchanged if within the limit). `tail` = keep the tail."""
    if len(text) <= limit:
        return text
    note = "[result truncated: original %d chars, returned only the %s %d chars (%s)]" % (len(text), "last" if tail else "first", limit, why)
    if tail:
        return note + "\n" + (text[-limit:] if limit > 0 else "")
    return text[:limit] + "\n" + note


class Guard:
    """One round's fence + ledger (thread-safe). The relay calls `on_tool_call` / `on_tool_result` per request.

    The total limit is counted by **reservation**: tool calls in one Pi batch may run in parallel and the whole batch's `tool_call` verdicts come before any result; each allowed call
    reserves `min(per-call limit, remaining)`, settled when its result comes back (that result gets at most `min(per-call limit, its reservation + free budget now)`) -- the call that finds the
    remaining budget fully reserved is blocked **before it executes**. Reservations are queued per `toolCallId` (the same id / an empty id several times settles first-in-first-out; never overwritten, never unsettleable).
    Ids asked / settled are recorded (`asked_ids` / `settled_ids`) so the caller can reconcile them with the calls Pi really executed (`loop._guard_missed`).
    `received` = when the relay got the request (`time.monotonic()`); when given, the timeout is judged against `ANSWER_BUDGET_S` ("Verdict budget" in the module docstring),
    and timeout judgement and bookkeeping happen under the same lock (never book success first and discover the timeout later)."""

    def __init__(self, policy: Policy, *, home: Optional[str] = None,
                 scrub: Optional[Callable[[str], str]] = None) -> None:
        self.policy = policy
        self.home = os.environ.get("HOME", "") if home is None else home       # same source as Pi (os.homedir() reads HOME)
        self.scrub = scrub
        self.lock = threading.Lock()
        self.used = 0                       # chars already returned to the model
        self.reserved = 0                   # reservations for allowed calls whose results are not back yet
        self.holds: Dict[str, List[int]] = {}   # key (toolCallId, or anon:<tool name> when empty) -> reservations, settled FIFO
        self.asked = 0                      # how many tool_call questions the extension asked
        self.asked_ids: List[str] = []      # toolCallIds that were allowed
        self.settled_ids: List[str] = []    # toolCallIds that were settled (sent a tool_result)
        self.calls: List[Dict[str, Any]] = []

    @staticmethod
    def _key(name: str, cid: str) -> str:
        return cid or "anon:" + name

    @staticmethod
    def _overdue(received: Optional[float]) -> bool:
        return received is not None and time.monotonic() - received > ANSWER_BUDGET_S

    def on_tool_call(self, tool: Any, args: Any, call_id: Any = "", received: Optional[float] = None) -> Dict[str, Any]:
        """-> `{"block": bool, "reason": str}` (the extension obeys; for a blocked call Pi gives the model an error result directly, without `on_tool_result`)."""
        name, cid = str(tool or ""), str(call_id or "")
        lim = self.policy.limits
        with self.lock:
            self.asked += 1
            room = lim.total_output_chars - self.used - self.reserved
            kind, reason = call_verdict(self.policy, name, args, room, self.home, self.reserved)
            if not kind and self._overdue(received):        # the extension has most likely already blocked: never book an allow here and reserve budget that can never settle
                kind, reason = BLOCK_TIMEOUT, ("not executed: the local guard could not decide within %d seconds. Call again if still needed"
                                               % ANSWER_BUDGET_S)
            if kind:
                self.calls.append({"name": name, "id": cid, "ok": False, "error": kind})
            else:
                hold = min(lim.tool_output_chars, room)
                self.holds.setdefault(self._key(name, cid), []).append(hold)
                self.reserved += hold
                self.asked_ids.append(cid)
        return {"block": bool(kind), "reason": reason}

    def on_tool_result(self, tool: Any, content: Any, is_error: Any, call_id: Any = "",
                       received: Optional[float] = None) -> Dict[str, Any]:
        """-> `{"content": [...]}` (plus `"isError": true` when withheld for a scrub failure / verdict timeout): body clipped by reservation / per-call / total limits (rules in the module docstring)."""
        name, cid = str(tool or ""), str(call_id or "")
        parts = content if isinstance(content, list) else []
        text = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
        images = [p for p in parts if isinstance(p, dict) and p.get("type") == "image"]
        scrub_err = ""
        if self.scrub is not None:
            try:
                text = str(self.scrub(text))
            except Exception as e:  # noqa: BLE001 -- the caller's scrub function broke: withhold this result, never pass the original
                scrub_err = type(e).__name__
        lim = self.policy.limits
        with self.lock:
            q = self.holds.get(self._key(name, cid))
            if q:
                self.reserved -= q.pop(0)
                if not q:
                    del self.holds[self._key(name, cid)]
            self.settled_ids.append(cid)
            free = max(0, lim.total_output_chars - self.used - self.reserved)
            limit = min(lim.tool_output_chars, free)
            if scrub_err:
                self.calls.append({"name": name, "id": cid, "ok": False, "error": "scrub_failed", "chars": len(text),
                                   "kept": 0, "cut": ""})
                return {"content": [{"type": "text", "text": "[result withheld: the caller's scrub failed (%s)]" % scrub_err}],
                        "isError": True}
            if self._overdue(received):     # the extension has most likely timed out and withheld it itself: withhold and book the same here (never book success or count it toward the total)
                self.calls.append({"name": name, "id": cid, "ok": False, "error": BLOCK_TIMEOUT, "chars": len(text),
                                   "kept": 0, "cut": ""})
                return {"content": [{"type": "text", "text": "[result withheld: the local guard could not decide within %d seconds]" % ANSWER_BUDGET_S}],
                        "isError": True}
            kept = min(len(text), limit)
            by_total = limit < lim.tool_output_chars
            if not by_total:
                why = "per-call limit %d chars" % lim.tool_output_chars
            elif self.used + kept >= lim.total_output_chars:
                why = "round total limit of %d chars used up; no more tools will run" % lim.total_output_chars
            else:
                why = "only %d chars left in the round total (limit %d chars)" % (limit, lim.total_output_chars)
            kept_text = clip_text(text, limit, tail=name in TAIL_TOOLS, why=why)
            self.used += kept
            cut = "" if len(text) <= limit else (CUT_TOTAL if by_total else CUT_TOOL)
            self.calls.append({"name": name, "id": cid, "ok": not bool(is_error), "error": "tool_error" if is_error else "",
                               "chars": len(text), "kept": kept, "cut": cut})
        out: List[Dict[str, Any]] = [{"type": "text", "text": kept_text}]
        if images and limit > 0:
            out += images
        elif images:
            out[0]["text"] += "\n[%d image(s) omitted: this round's total tool output limit reached]" % len(images)
        return {"content": out}

    def summary(self) -> Dict[str, Any]:
        with self.lock:
            calls = [dict(c) for c in self.calls]
            used, asked = self.used, self.asked
            asked_ids, settled_ids = list(self.asked_ids), list(self.settled_ids)
        return {"used_chars": used, "calls": calls, "asked": asked, "asked_ids": asked_ids, "settled_ids": settled_ids,
                "tools": list(self.policy.tools),
                "succeeded": sum(1 for c in calls if c["ok"]),
                "blocked": sum(1 for c in calls if c["error"] in (BLOCK_NOT_ALLOWED, BLOCK_OUTSIDE, BLOCK_TOTAL,
                                                                  BLOCK_RESERVED, BLOCK_BAD_INPUT)),
                "scrub_failed": sum(1 for c in calls if c["error"] == "scrub_failed"),
                "timed_out": sum(1 for c in calls if c["error"] == BLOCK_TIMEOUT),
                "truncated": sum(1 for c in calls if c.get("cut"))}
