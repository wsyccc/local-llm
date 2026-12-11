# -*- coding: utf-8 -*-
"""local_llm.serve.sched -- admits requests into the engine **fairly per caller**, inside the proxy (design doc `docs/design/serve.md` §Scheduling).

## Why queue in the proxy rather than in the engine
The resident profile (`vlm-dflash2`) runs speculative decoding, and the engine processes batch by batch, serially (the comment on `config.ENGINE_SLOTS` has the source lines and evidence);
once a request is in the engine's own queue, the proxy can neither reorder nor take it back. So: **the engine gets at most `ENGINE_SLOTS` requests at a time; the rest queue here**.

## Criteria (pure functions, locked by tests/test_sched.py)
- `over_cap`: this caller's pending requests (running + queued) have reached the deployment config's `callers.<name>.max_pending` -> immediate 429 (it only fills its own quota).
- `pick_next`: who gets a free slot -- priority first (`config.PRIORITIES` order: interactive -> background -> batch; **a starving "caller × priority" goes ahead of
  interactive**, see `starved`); within one priority callers **take turns**: the caller admitted least recently goes first (never-admitted first of all), FIFO within one caller.
  => if one side keeps pushing requests, the other side gets the very next free slot.
- `pick_victims` / `preemptions`: all slots busy and a higher priority is waiting -> preempt a running request that is **of a later priority, preemptible (streaming), and not protected**
  (`can_preempt`: interactive preempts background / batch, background preempts batch, never within the same priority); latest priority first, within one priority the most recently started (least wasted work). Background preempts batch because
  an agent session (background) has a flow waiting on every round, while a bulk summary (batch) holds the slot 40–60s; at the same priority agent rounds mostly hit queue timeouts.
  **The starving** pair can additionally preempt **any non-interactive** streaming request (`can_preempt_hungry`; friday 2026-12-02: a single Gideon background request held the slot
  7–10 minutes, the starving work/batch only queued 30s before timing out and leaving, so it was never in the queue when the slot freed and never caught up; pitfall card
  `docs/pitfalls/serve/starved-waiter-must-be-able-to-preempt.md`). A freed slot **goes first to the request it was preempted for** (⛔ don't recompute starvation and re-pick: queued siblings of the preempted pair
  would "become starving" at that moment, jump ahead, and a stream would have been killed for nothing). A pair preempted because someone else was starving records a "debt" = the work it lost: while the debt exists its admitted requests
  are all `shielded` (no longer preempted **across priorities** by starving pairs; preemption allowed by priority still applies), protected until they finish; the debt is cleared only when "one protected request of this pair runs to completion having really held the slot for
  max(lost time, starvation threshold)" / "this pair has been quiet for `demand_gap_s`" / "it has hung for `config.SLOT_HELD_HARD_S`" (⛔ don't track it as "the next request", don't use "a time window since
  the preemption", don't compare only against the lost time: a short request of the same pair would use up the debt first / the retry queues behind its preemptor and siblings, the window expires first / a long job preempted seconds after starting is cleared by any short request
  -- and the long one gets preempted once per starvation window and never finishes, the livelock measured in two review rounds). The preempted pair's demand timer is not reset
  (latest arrival is set to the preemption moment: that request will come back). Cost: while shielded, other starving pairs get in only when the slot changes hands while they happen to be queued; worst case they wait for the whole protected long job.
- `demand_update` / `starved` (starvation protection, the other direction of "no blocking each other"; background and batch counted separately per "caller × priority"): the timer uses **its own waiting fact**
  -- the **arrival** time of the first unserved request in this demand period (knowledge card `fairness-key-must-be-the-other-sides-clock`; ⛔ don't count from "being preempted":
  while higher priorities keep queueing it never even gets admitted, so it is never preempted). No new request for `config.BG_DEMAND_GAP_S` = the demand period is over;
  finishing one (`release(done=True)`) = reset; having one running right now = being served, not starving (timer not reset). Waiting the full `config.BG_STARVATION_S` ->
  one of its requests **goes ahead of interactive**,
  and once admitted is non-preemptible (`protected`, until done) => even with higher priorities saturated, it finishes at least one per `BG_STARVATION_S`.
  A queued request that crosses the threshold while waiting -> re-ranked on the spot (`acquire`'s wait loop; ⛔ don't check starvation only when someone arrives / leaves).
  The Retry-After for rejected background / batch is no later than the moment its demand period reaches the threshold (`come_back_by`): it returns exactly when it may preempt, without an extra round trip.
- Queued longer than `config.QUEUE_WAIT_MAX_S[priority]` -> 503 (`timeout`); client left while queued -> dequeued (`gone`), never wastes the engine.
- Scheduler events (`EVENTS`; `Scheduler(on_event=…)`, the proxy writes them to `<usage_dir>/sched/<day>.jsonl`, `usage.SchedLog`; read back via the CLI
  `local-llm serve sched-log`): admitted / released / preempted / queue timeout / left while queued / starvation start / starvation end, each with "caller × priority" and seconds,
  so "who held the slot, who waited how long, and why" can be reconstructed afterwards. The callback runs under the scheduler's lock => only O(1) work allowed (the proxy enqueues and another thread writes to disk).
- Proxy shutdown (`close`, code-swap restart) -> queued and later arrivals get 503 at once (`closed`, Retry-After `config.RESTART_RETRY_AFTER_S`).

## Usage (proxy)
    t = sched.acquire(caller, priority, preemptible=stream, client_gone=fn)   # blocks until admitted / rejected
    if t.outcome != "admitted": answer 429 / 503 (t.status, t.retry_after_s, t.why)
    t.set_cancel(function that drops the engine connection)   # the scheduler calls it on preemption (from another thread)
    … forward …; t.preempted -> tell the client it was "preempted"
    sched.release(t, done=…)                 # in finally, **called for every ticket** (preempted ones too); repeated calls are harmless.
                                             # done = this request ran to completion (not preempted, or the stream had already ended normally when preempted)
"""
from __future__ import annotations

import itertools
import math
import os
import random
import sys
import threading
import time
from typing import AbstractSet, Callable, Dict, List, Mapping, Optional, Sequence, Tuple


from local_llm.serve import config as C

#: Values of `Ticket.outcome` (the `queue` field of the usage log).
ADMITTED = "admitted"     # admitted to the engine (stays so whether it finishes or errors; preemption is recorded as PREEMPTED)
FULL = "full"             # this caller's pending requests hit its quota -> 429
TIMEOUT = "timeout"       # queued up to the limit without being served -> 503
GONE = "gone"             # client left while queued -> no answer (nobody to receive it)
PREEMPTED = "preempted"   # preempted by interactive while running -> 503 / error event in the stream
CLOSED = "closed"         # the proxy is shutting down (`Scheduler.close`; code-swap restart) -> 503 + Retry-After
OUTCOMES = (ADMITTED, FULL, TIMEOUT, GONE, PREEMPTED, CLOSED)
#: Outcome -> machine-readable reason for the client (`reason` in the error body; clients map it to `stop_reason`).
REASON_OF = {FULL: C.REASON_QUEUE_FULL, TIMEOUT: C.REASON_QUEUE_TIMEOUT, PREEMPTED: C.REASON_PREEMPTED,
             CLOSED: C.REASON_RESTARTING}
#: How often (seconds) a queued request checks whether the client is still there / whether it has starved enough to preempt.
POLL_S = 0.25
#: Scheduler events (the `event` key of the dict passed to `Scheduler(on_event=…)`).
EV_ADMIT = "admit"                 # admitted to the engine (queue_wait_s / protected / shielded)
EV_RELEASE = "release"             # slot released (held_s; done = ran to completion)
EV_PREEMPT = "preempt"             # preemption (the preempted request + its preemptor + by_hunger)
EV_TIMEOUT = "timeout"             # queued up to the limit without being served (waited_s / retry_after_s)
EV_GONE = "gone"                   # client left while queued
EV_STARVE_START = "starve_start"   # a "caller × priority" starts starving (waited_s = how long this demand period has waited)
EV_STARVE_END = "starve_end"       # starvation over (why = admitted got a slot / served finished one / quiet stopped arriving)
EVENTS = (EV_ADMIT, EV_RELEASE, EV_PREEMPT, EV_TIMEOUT, EV_GONE, EV_STARVE_START, EV_STARVE_END)
#: Reason given to the client of a preempted request (`proxy.client_message` prepends an English tag).
PREEMPT_WHY = "preempted by a higher-priority (%s) request (yielding)"
PREEMPT_HUNGRY_WHY = "yielded to starving %s (starvation protection: none of its requests served in %ds)"


class Ticket:
    """A generation request's ticket in the scheduler. `outcome` is set when `acquire` returns (changed to PREEMPTED on preemption)."""

    def __init__(self, seq: int, caller: str, priority: str, preemptible: bool, enq: float):
        self.seq = seq
        self.caller = caller
        self.priority = priority
        self.preemptible = bool(preemptible)
        self.enq = enq
        self.started: Optional[float] = None
        self.outcome = ""
        self.status = 0
        self.retry_after_s = 0
        self.why = ""
        self.queue_wait_ms: Optional[int] = None
        self._cancel: Optional[Callable[[], None]] = None
        self._lock = threading.Lock()
        self._preempted = False
        self._preempt_evt = threading.Event()
        #: Set at admission: this request is starvation-protected (non-preemptible).
        self.protected = False
        #: Set at admission: its pair is in debt (one of its requests was preempted because someone else starved, and the lost work isn't made up yet) => until this one finishes it is not preempted across priorities by starving pairs (priority-based preemption still applies).
        self.shielded = False
        #: Already re-ranked once while queued because "it has starved enough" (`acquire`'s wait loop; only once).
        self._kicked = False
        #: Not served by this moment -> 503 (set at enqueue by `acquire`; `_expire` ends them in bulk).
        self.deadline: Optional[float] = None
        self.wait_s = 0.0
        #: Last time bytes were read from the engine (scheduler clock; the proxy records it per forwarded chunk, `Scheduler.note_progress`).
        #: None = nothing emitted yet. The health check uses it to judge whether a streaming request is "stuck".
        self.progress_at: Optional[float] = None

    @property
    def preempted(self) -> bool:
        return self._preempted

    def wait_preempted(self, timeout_s: float) -> bool:
        """Wait up to `timeout_s` seconds; preempted meanwhile -> True (used for background's "pause after getting the slot", `config.BACKGROUND_SETTLE_S`)."""
        return self._preempt_evt.wait(max(0.0, float(timeout_s)))

    def set_cancel(self, fn: Callable[[], None]) -> None:
        """Register "drop the engine connection". Already preempted -> called on the spot (the preempted-before-connecting case)."""
        with self._lock:
            self._cancel = fn
            fire = self._preempted
        if fire:
            _safe(fn)

    def _preempt(self, why: str = "") -> None:
        with self._lock:
            if self._preempted:
                return
            # fill in the fields the response needs before flipping `_preempted`: once another thread sees "preempted", Retry-After / why must already be there
            self.outcome = PREEMPTED
            self.status = 503
            self.retry_after_s = C.PREEMPTED_RETRY_AFTER_S
            self.why = why or PREEMPT_WHY % "higher priority"
            self._preempted = True
            fn = self._cancel
        self._preempt_evt.set()
        if fn is not None:
            _safe(fn)


def _safe(fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception as e:  # noqa: BLE001 -- failing to drop the connection must not take the scheduler down
        print(f"[local-llm-proxy] failed to drop the engine connection on preemption: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


# ── pure functions (criteria) ────────────────────────────────────────────────
def over_cap(caller: str, pending: int, caps: Mapping[str, int]) -> bool:
    """`pending` = this caller's pending count right now (excluding the request being admitted). A caller without a declared quota -> KeyError (⛔ no default)."""
    return pending >= int(caps[caller])


def _rank(priority: str) -> int:
    return C.PRIORITIES.index(priority)


#: Starvation protection counts per "caller × priority" (interactive excluded: it is already first).
Starved = AbstractSet[Tuple[str, str]]


def can_preempt(waiting_priority: str, running_priority: str) -> bool:
    """Can the waiting priority preempt the running one (pure function): earlier preempts later; never within the same priority."""
    return _rank(waiting_priority) < _rank(running_priority)


def _tier(t: Ticket, starved: Starved) -> int:
    if t.priority != C.PRIORITY_INTERACTIVE and (t.caller, t.priority) in starved:
        return -1                                      # starving background / batch: ahead of interactive
    return _rank(t.priority)


def pick_next(waiting: Sequence[Ticket], last_admit: Mapping[str, float],
              starved: Starved = frozenset()) -> Optional[Ticket]:
    """Who gets one free slot (pure function). See "Criteria" in the module docstring."""
    if not waiting:
        return None
    top = min(_tier(t, starved) for t in waiting)
    tier = [t for t in waiting if _tier(t, starved) == top]
    heads: Dict[str, Ticket] = {}
    for t in sorted(tier, key=lambda x: x.seq):
        heads.setdefault(t.caller, t)
    return min(heads.values(), key=lambda t: (last_admit.get(t.caller, float("-inf")), t.seq))


def demand_update(prev: Optional[Tuple[float, float]], now: float,
                  gap_s: float = C.BG_DEMAND_GAP_S) -> Tuple[float, float]:
    """Pure function: another background request arrived -> this demand period's `(start, latest arrival)`. If the previous period has had no arrival for `gap_s` -> start a new one."""
    if prev is None or now - prev[1] > float(gap_s):
        return (now, now)
    return (prev[0], now)


def starved(episode: Optional[Tuple[float, float]], now: float, *, pending: bool, serving: bool = False,
            limit_s: float = C.BG_STARVATION_S, gap_s: float = C.BG_DEMAND_GAP_S) -> bool:
    """Pure function: is this caller's background starving. `episode` = result of `demand_update` (None = no unserved background demand);
    `pending` = it has background requests queued / running now; `serving` = it has one **running** right now (holding the slot = being served, ⛔ not starving; the timer is not reset,
    and keeps counting if that one gets preempted). Demand still alive (queued, or arrived within `gap_s`), not being served, and waited the full `limit_s` -> True.
    Why `serving`: one long request running past the threshold by itself would get its pair judged "starving" -- making it the non-preemptible "catching up" pair, so the truly starving pair could not preempt it
    (friday 2026-12-02: one gideon/background request held the slot 7–10 minutes)."""
    if episode is None or serving:
        return False
    alive = pending or now - episode[1] <= float(gap_s)
    return alive and now - episode[0] >= float(limit_s)


def eta_s(running: Sequence[Ticket], ahead: Sequence[Ticket], hold_s: Mapping[str, float], now: float) -> float:
    """Roughly how long until everything ahead finishes (pure function) = remaining time of each running one (estimated hold − elapsed, at least 0) +
    estimated hold of each one queued ahead. `hold_s` = per-priority estimate of "how long one holds the slot" (`Scheduler` keeps a moving average over finished requests)."""
    left = sum(max(0.0, float(hold_s[t.priority]) - (now - (t.started if t.started is not None else now)))
               for t in running)
    return left + sum(float(hold_s[t.priority]) for t in ahead)


def stagger_eta(eta: float, promised: Sequence[float], now: float, hold_s: float) -> float:
    """Queue behind the "come back at" times already promised (pure function): earlier rejections at the same priority have left the queue with agreed return times;
    this one must come after the latest of them plus one more hold -- otherwise requests timing out at the same moment compute the same number and come back together to collide again.
    Times in `promised` that are already past are ignored."""
    later = [p for p in promised if p > now]
    return max(float(eta), max(later) - now + float(hold_s)) if later else float(eta)


def retry_after_estimate(eta: float, *, floor_s: float, cap_s: float, jitter: float, u: float) -> int:
    """How long to tell a rejected caller to wait (pure function): `eta` clamped to [floor_s, cap_s], multiplied by jitter in [1−jitter, 1+jitter]
    (`u` ∈ [0,1) is an injected random number), rounded, at least 1 second."""
    base = min(float(cap_s), max(float(floor_s), float(eta)))
    return max(1, int(round(base * (1.0 - float(jitter) + 2.0 * float(jitter) * float(u)))))


def can_preempt_hungry(running: Ticket) -> bool:
    """What else a starving pair may preempt (pure function): running **non-interactive** requests (interactive = someone waiting and short, ⛔ never preempted), unless admitted "on debt"
    (`shielded`: its pair is in debt). Preemptible / not protected / not starving itself are pre-filtered by `preemptions`' candidates."""
    return running.priority != C.PRIORITY_INTERACTIVE and not running.shielded


def preemptions(running: Sequence[Ticket], waiting: Sequence[Ticket], free_slots: int,
                starved: Starved = frozenset(), last_admit: Optional[Mapping[str, float]] = None
                ) -> List[Tuple[Ticket, Ticket]]:
    """Which requests to preempt and on whose behalf (pure function) -> `[(victim, preemptor), …]`. Waiters are ordered by admission order (repeated `pick_next`: priority first, turns within a priority;
    `last_admit` as in `pick_next`); the first `free_slots` get free slots and need no preemption; each of the rest picks a running request it may preempt that is "preemptible + not protected + whose
    'caller × priority' is not starving": ordinary ones by priority (`can_preempt`); **starving** ones may additionally preempt any non-interactive across priorities (`can_preempt_hungry`; one pair
    preempts across priorities only once at a time) -- if it only waited for a free slot, a background stream holding the slot for minutes would make it queue to the limit and leave, and it would not be in the queue when the slot frees (hit on friday 2026-12-02).
    Latest priority first, most recently started first within a priority (least wasted work). A starving pair's running requests are not preempted: that is exactly it catching up on the starved demand."""
    rest, order = list(waiting), []
    while rest:
        nxt = pick_next(rest, last_admit or {}, starved)
        order.append(nxt)
        rest = [t for t in rest if t is not nxt]
    cands = [t for t in running if t.preemptible and not t.protected and not t.preempted
             and (t.caller, t.priority) not in starved]
    out: List[Tuple[Ticket, Ticket]] = []
    jumped: set = set()                                    # starving pairs that already preempted one across priorities
    for w in order[max(0, free_slots):]:
        hungry = _tier(w, starved) < 0 and (w.caller, w.priority) not in jumped
        pool = [r for r in cands if all(r is not v for v, _ in out)
                and (can_preempt(w.priority, r.priority) or (hungry and can_preempt_hungry(r)))]
        if pool:
            v = max(pool, key=lambda r: (_rank(r.priority), r.started or 0.0, r.seq))
            if not can_preempt(w.priority, v.priority):
                jumped.add((w.caller, w.priority))
            out.append((v, w))
    return out


def pick_victims(running: Sequence[Ticket], waiting: Sequence[Ticket], free_slots: int,
                 starved: Starved = frozenset()) -> List[Ticket]:
    """Which requests to preempt (pure function; only the victim column of `preemptions`)."""
    return [v for v, _w in preemptions(running, waiting, free_slots, starved)]


def come_back_by(retry_after_s: int, episode: Optional[Tuple[float, float]], now: float, limit_s: float) -> int:
    """When a rejected background / batch request should come back (pure function): no later than the moment its demand period has waited the full `limit_s` (rounded up, so it qualifies on return),
    and on return it may preempt (`preemptions`). `episode` = result of `demand_update` (None / already full = unchanged)."""
    if episode is None:
        return int(retry_after_s)
    left = float(episode[0]) + float(limit_s) - float(now)
    if 0.0 < left < float(retry_after_s):
        return max(1, int(math.ceil(left)))
    return int(retry_after_s)


# ── the stateful scheduler ───────────────────────────────────────────────────
class Scheduler:
    def __init__(self, *, caps: Mapping[str, int], slots: int = C.ENGINE_SLOTS,
                 max_wait_s: Mapping[str, float] = C.QUEUE_WAIT_MAX_S,
                 retry_after_s: Mapping[str, int] = C.RETRY_AFTER_S, starvation_s: float = C.BG_STARVATION_S,
                 demand_gap_s: float = C.BG_DEMAND_GAP_S, clock: Callable[[], float] = time.monotonic,
                 retry_after_max_s: Mapping[str, int] = C.RETRY_AFTER_MAX_S, jitter: float = C.RETRY_AFTER_JITTER,
                 est_hold_s: Mapping[str, float] = C.EST_HOLD_S, rand: Optional[Callable[[], float]] = None,
                 priorities: Sequence[str] = C.PRIORITIES, on_event: Optional[Callable[[dict], None]] = None):
        """`priorities` = which priorities this scheduler accepts (generation = all of `config.PRIORITIES`; embedding uses only interactive / background,
        `config.EMBED_SCHED_PRIORITY`). Every timing table must cover them (missing -> KeyError, ⛔ no default).
        `on_event` = where scheduler events go (`EVENTS`; None = not recorded). Called under the lock: only O(1) work, and a raise must not take the scheduler down."""
        if int(slots) < 1:
            raise ValueError("slots must be at least 1")
        self.priorities = tuple(priorities)
        if not self.priorities or any(p not in C.PRIORITIES for p in self.priorities):
            raise ValueError("priorities must come from %s, got %r" % (" / ".join(C.PRIORITIES), priorities))
        self.slots = int(slots)
        self.caps = dict(caps)
        self.max_wait_s = dict(max_wait_s)
        self.retry_after_s = dict(retry_after_s)
        self.starvation_s = float(starvation_s)
        self.demand_gap_s = float(demand_gap_s)
        self.clock = clock
        self.retry_after_max_s = dict(retry_after_max_s)
        self.jitter = float(jitter)
        self.on_event = on_event
        #: Per-priority estimate of "how long one holds the slot": initially `config.EST_HOLD_S`, then a moving average over finished requests (`release`).
        self._hold: Dict[str, float] = {p: float(est_hold_s[p]) for p in self.priorities}
        self.rand = rand or random.random
        #: Per-priority "come back at" times already promised to rejected requests (`stagger_eta`; past ones cleared along the way).
        self._promised: Dict[str, List[float]] = {p: [] for p in self.priorities}
        self._cv = threading.Condition()
        self._seq = itertools.count(1)
        self._waiting: List[Ticket] = []
        self._running: List[Ticket] = []
        self._last_admit: Dict[str, float] = {}
        #: (caller, priority) -> this period's unserved demand `(start, latest arrival)` (`demand_update`; cleared on one finished / expiry; interactive not counted).
        self._demand: Dict[Tuple[str, str], Tuple[float, float]] = {}
        #: Pairs already reported as "starvation started" -> the start of that demand period (for reporting "starvation over").
        self._hungry: Dict[Tuple[str, str], float] = {}
        #: Debt: (caller, priority) -> (lost time, this pair's latest appearance, moment recorded); while in debt its admitted requests are all `shielded` until they finish.
        #: Cleared when: a protected request of this pair runs to completion having really held the slot for max(lost time, starvation threshold) (`release`); or the pair has been quiet for `demand_gap_s`;
        #: or it has hung for `config.SLOT_HELD_HARD_S` (the cap on a legitimate slot hold, `_starved`). ⛔ Don't track it as "the next request" / "a time window" (see the module docstring).
        self._owed: Dict[Tuple[str, str], Tuple[float, float, float]] = {}
        #: The proxy is shutting down (`close`): `(why, retry_after_s)`; None = normal.
        self._closed: Optional[Tuple[str, int]] = None

    # called under the lock
    def _emit(self, event: str, **fields) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(dict(fields, event=event))
        except Exception as e:  # noqa: BLE001 -- failing to record an event must not take the scheduler down
            try:
                print(f"[local-llm-proxy] scheduler event not recorded: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            except Exception:  # noqa: BLE001 -- stderr is broken too: ⛔ don't let the exception escape mid-admission (ticket in running but nobody releases it = the slot is lost)
                pass

    def _starved(self, now: float) -> set:
        out = set()
        for key, ep in list(self._demand.items()):
            pending = any((x.caller, x.priority) == key for x in self._waiting + self._running)
            if not pending and now - ep[1] > self.demand_gap_s:
                del self._demand[key]                      # this demand period is long gone: clear it, ⛔ don't leave it to misjudge the next one
                continue
            serving = any((x.caller, x.priority) == key for x in self._running)
            if starved(ep, now, pending=pending, serving=serving, limit_s=self.starvation_s, gap_s=self.demand_gap_s):
                out.add(key)
        for key, (_lost, seen, since) in list(self._owed.items()):
            quiet = now - seen > self.demand_gap_s and not any((x.caller, x.priority) == key
                                                                for x in self._waiting + self._running)
            if quiet or now - since > C.SLOT_HELD_HARD_S:
                del self._owed[key]                        # went quiet (that request won't come back) / hit the cap on a legitimate slot hold: clear the debt
        for key in out:
            if key not in self._hungry:
                self._hungry[key] = self._demand[key][0]
                self._emit(EV_STARVE_START, caller=key[0], priority=key[1],
                           waited_s=round(now - self._demand[key][0], 1))
        for key in [k for k in self._hungry if k not in out]:
            since = self._hungry.pop(key)
            why = "admitted" if any((x.caller, x.priority) == key for x in self._running) else "quiet"
            self._emit(EV_STARVE_END, caller=key[0], priority=key[1], why=why, waited_s=round(now - since, 1))
        return out

    def _dispatch(self) -> None:
        now = self.clock()
        hungry = self._starved(now)
        beneficiaries: List[Ticket] = []
        for v, w in preemptions(self._running, self._waiting, self.slots - len(self._running), hungry, self._last_admit):
            self._running.remove(v)
            held = now - (v.started if v.started is not None else now)
            key = (v.caller, v.priority)
            ep = self._demand.get(key)                     # the preempted request will come back: demand timer not reset, latest arrival set to now
            self._demand[key] = (ep[0], now) if ep is not None else (now, now)
            by_hunger = _tier(w, hungry) < 0 and not can_preempt(w.priority, v.priority)
            if by_hunger:
                prev = self._owed.get(key)
                self._owed[key] = (max(held, prev[0]), now, prev[2]) if prev is not None else (held, now, now)
                waited = int(now - self._demand[(w.caller, w.priority)][0])
                v._preempt(PREEMPT_HUNGRY_WHY % (demand_label(w.caller, w.priority), waited))
            else:
                v._preempt(PREEMPT_WHY % w.priority)
            self._emit(EV_PREEMPT, caller=v.caller, priority=v.priority, seq=v.seq, held_s=round(held, 1),
                       by_caller=w.caller, by_priority=w.priority, by_seq=w.seq, by_hunger=by_hunger)
            beneficiaries.append(w)
        admitted = False
        for w in beneficiaries:
            # the freed slot goes first to the request it was preempted for, using the starving set computed before preemption (⛔ don't recompute: queued siblings of the preempted pair would "become starving" and jump ahead)
            if len(self._running) < self.slots and any(x is w for x in self._waiting):
                self._admit(w, now, hungry)
                admitted = True
        while len(self._running) < self.slots:
            now = self.clock()
            hungry = self._starved(now)
            t = pick_next(self._waiting, self._last_admit, hungry)
            if t is None:
                break
            self._admit(t, now, hungry)
            admitted = True
        if admitted:
            self._starved(self.clock())                    # the pair that got the slot records "starvation over" right away (⛔ don't wait for the next arrival)
        self._cv.notify_all()

    def _admit(self, t: Ticket, now: float, hungry: AbstractSet[Tuple[str, str]]) -> None:
        """Called under the lock: admit queued `t` into the engine (`hungry` = the starving set used to decide `protected`)."""
        self._waiting.remove(t)
        t.started = now
        t.outcome = ADMITTED
        t.queue_wait_ms = int((now - t.enq) * 1000)
        key = (t.caller, t.priority)
        t.protected = t.priority != C.PRIORITY_INTERACTIVE and key in hungry
        t.shielded = key in self._owed
        self._last_admit[t.caller] = now
        self._running.append(t)
        self._emit(EV_ADMIT, caller=t.caller, priority=t.priority, seq=t.seq, queue_wait_s=round(now - t.enq, 1),
                   stream=t.preemptible, protected=t.protected, shielded=t.shielded)

    def _retry_after(self, priority: str, ahead: Sequence[Ticket], now: float, caller: str) -> int:
        """Called under the lock: estimate this request's Retry-After from "how long until everything ahead finishes" (`eta_s` -> `stagger_eta` -> `retry_after_estimate`);
        background / batch are further capped at the moment their demand period hits the starvation threshold (`come_back_by`); the agreed return time is recorded (later rejections queue behind it)."""
        promised = [p for p in self._promised[priority] if p > now]
        eta = stagger_eta(eta_s(self._running, ahead, self._hold, now), promised, now, self._hold[priority])
        ra = retry_after_estimate(eta, floor_s=self.retry_after_s[priority], cap_s=self.retry_after_max_s[priority],
                                  jitter=self.jitter, u=self.rand())
        if priority != C.PRIORITY_INTERACTIVE and not any((x.caller, x.priority) == (caller, priority) for x in self._running):
            # this pair has one running now = being served, it won't count as starving at that moment either: ⛔ don't shorten it (a wasted round trip)
            ra = come_back_by(ra, self._demand.get((caller, priority)), now, self.starvation_s)
        self._promised[priority] = promised + [now + ra]
        return ra

    def acquire(self, caller: str, priority: str, *, preemptible: bool,
                client_gone: Optional[Callable[[], bool]] = None, wait_cap_s: Optional[float] = None) -> Ticket:
        """`wait_cap_s` = the longest the caller itself is willing to queue (header `config.QUEUE_BUDGET_HEADER`; can only shorten this priority's limit)."""
        if priority not in self.priorities:
            raise ValueError(f"unknown priority {priority!r} (this scheduler accepts only {' / '.join(self.priorities)})")
        # missing config table key -> fail before enqueueing (⛔ not a KeyError after admission: that ticket would hold the slot forever)
        wait_s, cap = float(self.max_wait_s[priority]), int(self.caps[caller])
        int(self.retry_after_s[priority]), int(self.retry_after_max_s[priority]), float(self._hold[priority])
        if wait_cap_s is not None:
            wait_s = max(0.0, min(wait_s, float(wait_cap_s)))
        with self._cv:
            t = Ticket(next(self._seq), caller, priority, preemptible, self.clock())
            if self._closed is not None:
                t.outcome, t.status, t.queue_wait_ms = CLOSED, 503, 0
                t.why, t.retry_after_s = self._closed
                return t
            if priority != C.PRIORITY_INTERACTIVE:
                key = (caller, priority)
                self._demand[key] = demand_update(self._demand.get(key), t.enq, self.demand_gap_s)
                if key in self._owed:
                    self._owed[key] = (self._owed[key][0], t.enq, self._owed[key][2])
            pending = sum(1 for x in self._waiting + self._running if x.caller == caller)
            if over_cap(caller, pending, self.caps):
                t.outcome, t.status, t.queue_wait_ms = FULL, 429, 0
                t.retry_after_s = self._retry_after(priority, list(self._waiting), t.enq, caller)   # rough time it would be served if queued at the tail
                t.why = f"{caller} already has the maximum of {cap} pending requests (running + queued)"
                return t
            self._waiting.append(t)
            self._dispatch()
            t.deadline, t.wait_s = t.enq + wait_s, wait_s
            while not t.outcome:
                now = self.clock()
                if now >= t.deadline:
                    self._expire(now)                      # ends it together with others due, in queue order (it is certainly among them)
                    break
                self._cv.wait(min(t.deadline - now, POLL_S))
                if not t.outcome and client_gone is not None and _gone(client_gone):
                    self._waiting.remove(t)
                    t.outcome, t.why = GONE, "client disconnected while queued"
                    now = self.clock()
                    self._emit(EV_GONE, caller=caller, priority=priority, seq=t.seq, waited_s=round(now - t.enq, 1))
                    self._dispatch()
                    break
                if (not t.outcome and not t._kicked and priority != C.PRIORITY_INTERACTIVE and self.clock() < t.deadline
                        and (caller, priority) in self._starved(self.clock())):
                    t._kicked = True                       # starved enough while queued: re-rank once on the spot (may preempt now), ⛔ don't idle until someone arrives / leaves
                    self._dispatch()
            if t.outcome != ADMITTED and t.queue_wait_ms is None:
                t.queue_wait_ms = int((self.clock() - t.enq) * 1000)
            return t

    def _expire(self, now: float) -> None:
        """Called under the lock: end **all** due queued requests together by seq (503 + Retry-After). Of several due at the same moment, whose thread wakes first is random;
        ending them one by one would give the earliest return time to whoever woke first -- the one at the front of the queue could end up last (measured)."""
        due = sorted((x for x in self._waiting if x.deadline is not None and now >= x.deadline), key=lambda x: x.seq)
        for x in due:
            self._waiting.remove(x)
            ahead = [y for y in self._waiting if (_rank(y.priority), y.seq) < (_rank(x.priority), x.seq)]
            x.outcome, x.status = TIMEOUT, 503
            x.retry_after_s = self._retry_after(x.priority, ahead, now, x.caller)
            x.why = f"queued {x.wait_s:g}s without being served (the engine is busy with other requests)"
            x.queue_wait_ms = int((now - x.enq) * 1000)
            self._emit(EV_TIMEOUT, caller=x.caller, priority=x.priority, seq=x.seq, waited_s=round(now - x.enq, 1),
                       retry_after_s=x.retry_after_s)
        if due:
            self._cv.notify_all()

    def release(self, t: Ticket, *, done: bool = False) -> None:
        """Must be called for every ticket (preempted ones too; repeated calls harmless). `done` = this request ran to completion -- one finished background request = this demand period was served,
        starvation timer reset (the proxy also passes True if the stream had already ended normally at the moment of preemption)."""
        with self._cv:
            now = self.clock()
            key = (t.caller, t.priority)
            if done and t.priority != C.PRIORITY_INTERACTIVE and t.outcome in (ADMITTED, PREEMPTED):
                self._demand.pop(key, None)
                if key in self._hungry:
                    since = self._hungry.pop(key)
                    self._emit(EV_STARVE_END, caller=t.caller, priority=t.priority, why="served",
                               waited_s=round(now - since, 1))
            if done and t.outcome == ADMITTED and t.started is not None and t in self._running:
                held = max(0.0, now - t.started)                        # how long this one really held the slot -> moving average
                self._hold[t.priority] += C.HOLD_EWMA_ALPHA * (held - self._hold[t.priority])
                if t.shielded and key in self._owed and held >= max(self._owed[key][0], self.starvation_s):
                    # a protected request really held the slot for the "lost time" and no less than the starvation threshold: debt repaid. ⛔ Don't compare only to lost time: a long job preempted right after starting (a few seconds lost)
                    # would be cleared by any short request of the same pair, and the long one preempted again next round -- requests shorter than the threshold never get starved out anyway; only long ones need protection
                    del self._owed[key]
            if t in self._running:
                self._running.remove(t)
                self._emit(EV_RELEASE, caller=t.caller, priority=t.priority, seq=t.seq, done=bool(done),
                           held_s=round(now - (t.started if t.started is not None else now), 1), stream=t.preemptible,
                           protected=t.protected, shielded=t.shielded)
            elif t in self._waiting:
                self._waiting.remove(t)
            else:
                return
            self._dispatch()

    def close(self, *, why: str, retry_after_s: int) -> int:
        """Proxy shutdown (`proxy.drain`): all queued requests end **at once** (503 + Retry-After, `CLOSED`), and any later acquire gets the same;
        running ones are left alone (the proxy drops their engine connections itself). -> how many ended on the spot. Repeated calls harmless."""
        with self._cv:
            self._closed = (str(why), int(retry_after_s))
            now = self.clock()
            n = 0
            for t in list(self._waiting):
                self._waiting.remove(t)
                t.outcome, t.status = CLOSED, 503
                t.why, t.retry_after_s = self._closed
                t.queue_wait_ms = int((now - t.enq) * 1000)
                n += 1
            self._cv.notify_all()
            return n

    def note_progress(self, t: Ticket) -> None:
        """Called by the proxy for every chunk forwarded from the engine (⛔ no lock: writes only a timestamp on this ticket)."""
        t.progress_at = self.clock()

    def snapshot(self) -> dict:
        """For `/healthz`: only callers / priorities / durations, ⛔ no content whatsoever. `running[].idle_s` = how long since bytes were last read from the engine (never emitted = since
        admission); `stream` = streaming (the health check judges "stuck" by `idle_s` only for streaming). Starving "caller × priority" pairs are written as `demand_label`."""
        with self._cv:
            now = self.clock()
            waiting: Dict[str, Dict[str, int]] = {}
            for t in self._waiting:
                waiting.setdefault(t.caller, {}).setdefault(t.priority, 0)
                waiting[t.caller][t.priority] += 1
            return {"slots": self.slots,
                    "est_hold_s": {p: round(v, 1) for p, v in self._hold.items()},
                    "bg_waiting_s": {demand_label(*k): round(now - ep[0], 1) for k, ep in self._demand.items()},
                    "starved": sorted(demand_label(*k) for k in self._starved(now)),
                    "running": [{"caller": t.caller, "priority": t.priority, "preemptible": t.preemptible,
                                 "stream": t.preemptible, "protected": t.protected, "shielded": t.shielded,
                                 "age_s": round(now - (t.started or now), 1),
                                 "idle_s": round(now - (t.progress_at if t.progress_at is not None else (t.started or now)), 1)}
                                for t in self._running],
                    "waiting": waiting}


def demand_label(caller: str, priority: str) -> str:
    """How "caller × priority" is written in the snapshot: background as the caller name only (same shape as the older snapshot), other priorities as `caller/priority`."""
    return caller if priority == C.PRIORITY_BACKGROUND else "%s/%s" % (caller, priority)


def _gone(fn: Callable[[], bool]) -> bool:
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001 -- unknown counts as still present (wait a bit longer rather than drop a request by mistake)
        return False
