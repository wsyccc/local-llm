# -*- coding: utf-8 -*-
"""Callers "don't block each other" -- `serve/sched.py` + proxy wiring (`serve/proxy.py`).

Covers:
- pure criteria: who is admitted (priority first, then round-robin, FIFO within a caller), who is preempted (only streaming background requests, latest-started first), quotas, the priority header, starvation protection;
- stateful scheduler: quota full -> 429, queue timeout -> 503, interactive preempts a streaming background request, non-streaming background can't be preempted, a client leaving while queued is dequeued;
- end to end through the proxy (a **serial** fake engine on local loopback: one request at a time, stops when the client disconnects): while a long background stream runs, a short interactive request barely waits,
  the preempted one gets an error event with retry_after + `reason`, the usage log records priority / outcome / queue time; quota full 429 (reason=queue_full);
  queue timeout 503 (reason=queue_timeout); shutdown wind-down (reason=restarting); engine stream cut (reason=engine_cut).
Expected values are always hand-written (⛔ never derived from the code under test).
"Fake engine still busy" is always gated by the `HOLD` event (⛔ never by an N chunks × gap total racing the queue limit); proxy cases each run in `exact` / `coalesced`
variants (the latter simulates timer coalescing in friday's dispatched sessions) -- pitfall card docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md.
"""
from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import TIMER_SLACK_S, make_deploy  # noqa: E402
from local_llm.serve import config as C  # noqa: E402
from local_llm.serve import proxy as PX  # noqa: E402
from local_llm.serve import sched as S  # noqa: E402
from local_llm.serve import usage as U  # noqa: E402

KW = "work-key-" + "w" * 40
KG = "gideon-key-" + "g" * 40
KE = "engine-key-" + "e" * 40
I, B = "interactive", "background"                   # hand-written: callers must copy these names verbatim (contract)
PROBE = "isolation-probe"


def _t(seq, caller, prio, *, preemptible=True, started=None):
    t = S.Ticket(seq, caller, prio, preemptible, float(seq))
    t.started = started
    return t


# ═══════════ pure functions ═══════════
def test_pick_next_interactive_first_then_round_robin_then_fifo():
    """Name the Break: ignoring priority (plain FIFO) -> part 1 red; no round-robin within a priority (plain seq) -> part 2 red; no FIFO within a caller -> part 3 red."""
    w1, w2, g1 = _t(1, "work", B), _t(2, "work", B), _t(3, "gideon", I)
    assert S.pick_next([w1, w2, g1], {}) is g1
    w3, g4 = _t(4, "work", B), _t(5, "gideon", B)
    # work was just admitted (time 9), gideon last at time 1 => gideon's turn, even with a larger ticket number
    assert S.pick_next([w3, g4], {"work": 9.0, "gideon": 1.0}) is g4
    # a caller never admitted goes first
    assert S.pick_next([w3, g4], {"work": 9.0}) is g4
    # same caller: FIFO
    a, b = _t(7, "work", B), _t(6, "work", B)
    assert S.pick_next([a, b], {}) is b
    assert S.pick_next([], {}) is None


def test_pick_victims_only_background_streams_latest_started_first():
    """Name the Break: allowing preemption of interactive / of non-streaming (the engine finishes non-streaming anyway) / of the earliest-started (most wasted work) -> red."""
    old_bg = _t(1, "work", B, started=10.0)
    new_bg = _t(2, "work", B, started=20.0)
    nonstream_bg = _t(3, "work", B, preemptible=False, started=30.0)
    inter = _t(4, "work", I, started=40.0)
    waiting_i = [_t(9, "gideon", I)]
    assert S.pick_victims([old_bg, new_bg, nonstream_bg, inter], waiting_i, 0) == [new_bg]
    assert S.pick_victims([nonstream_bg, inter], waiting_i, 0) == []
    # no preemption with a free slot; none when only background is waiting
    assert S.pick_victims([new_bg], waiting_i, 1) == []
    assert S.pick_victims([new_bg], [_t(9, "gideon", B)], 0) == []


def test_over_cap_counts_pending_and_refuses_undeclared_callers():
    assert S.over_cap("gideon", 3, {"gideon": 4}) is False
    assert S.over_cap("gideon", 4, {"gideon": 4}) is True
    with pytest.raises(KeyError):
        S.over_cap("stranger", 0, {"gideon": 4})


def test_priority_header_wins_garbage_is_an_error_absent_uses_the_callers_declaration():
    defaults = {"work": B, "gideon": I}                         # = the deployment config's caller_default_priority()
    assert C.priority_of("work", None, defaults) == (B, "")     # work side undeclared = background (yields to Gideon)
    assert C.priority_of("gideon", "", defaults) == (I, "")
    assert C.priority_of("gideon", " Background ", defaults) == (B, "")   # case / whitespace tolerant
    assert C.priority_of("work", "interactive", defaults) == (I, "")
    prio, err = C.priority_of("work", "urgent", defaults)
    assert prio == "" and "urgent" in err
    prio, err = C.priority_of("stranger", None, defaults)
    assert prio == "" and "stranger" in err


def test_priority_tables_cover_exactly_their_priorities():
    """Name the Break: adding a priority but forgetting its queue limit / Retry-After -> the scheduler KeyErrors only on its first request -> red.
    Generation has three priorities (interactive / background / batch); the embedding scheduler uses only interactive / background (the value of `EMBED_SCHED_PRIORITY`)."""
    assert C.PRIORITIES == (I, B, "batch")
    for table in (C.QUEUE_WAIT_MAX_S, C.RETRY_AFTER_S, C.RETRY_AFTER_MAX_S, C.EST_HOLD_S):
        assert set(table) == {I, B, "batch"}
    assert set(C.EMBED_SCHED_PRIORITY.values()) == set(C.EMBED_SCHED_PRIORITIES) == {I, B}
    for table in (C.EMBED_QUEUE_WAIT_MAX_S, C.EMBED_RETRY_AFTER_S, C.EMBED_RETRY_AFTER_MAX_S, C.EMBED_EST_HOLD_S):
        assert set(table) == {I, B}
    S.Scheduler(caps={"work": 1})                                  # production defaults: all three tables cover all three priorities, construction doesn't fail


def test_reason_of_maps_every_rejection_outcome_by_hand():
    """Rejected / cut outcome -> machine-readable reason. Name the Break: one missing -> that kind of 429 / 503 has an empty `reason` -> red."""
    assert S.REASON_OF == {"full": "queue_full", "timeout": "queue_timeout", "preempted": "preempted",
                           "closed": "restarting"}
    assert C.REASONS == ("queue_full", "queue_timeout", "preempted", "restarting", "engine_down", "engine_cut",
                         "rate_limited", "search_failed", "search_inconclusive")


# ═══════════ stateful scheduler ═══════════
def _sched(**kw):
    d = dict(slots=1, caps={"work": 3, "gideon": 2, PROBE: 2},
             max_wait_s={I: 0.6, B: 0.6}, retry_after_s={I: 5, B: 20},
             est_hold_s={I: 1.0, B: 1.0}, jitter=0.0, priorities=(I, B))   # all estimates below the floor => Retry-After = floor (hand-written 5 / 20)
    d.update(kw)
    return S.Scheduler(**d)


def _bg_acquire(sc, out, key, caller, prio, **kw):
    def go():
        out[key] = sc.acquire(caller, prio, **kw)
    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def _until(pred, timeout=5.0, what="condition"):
    """Ordering barriers always wait on **state** (scheduler snapshot / fake engine events), ⛔ never a fixed sleep (fixed sleeps reorder under load)."""
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out waiting for: " + what
        time.sleep(0.005)


def _n_waiting(sc, caller=None):
    return sum(sum(v.values()) for c, v in sc.snapshot()["waiting"].items() if caller is None or c == caller)


def test_caller_over_its_cap_gets_429_at_once_and_the_other_caller_still_gets_in():
    """Name the Break: quota counted globally (not per caller) -> gideon also gets 429; over-quota queued instead of rejected immediately -> takes > 0.5s."""
    sc = _sched(caps={"work": 1, "gideon": 1, PROBE: 2})       # gideon also gets only 1: a global count would make it full
    t1 = sc.acquire("work", B, preemptible=False)
    assert t1.outcome == S.ADMITTED
    t0 = time.monotonic()
    t2 = sc.acquire("work", B, preemptible=False)
    assert time.monotonic() - t0 < 0.5                            # rejected on the spot (queueing would wait the full 0.6s before 503)
    assert (t2.outcome, t2.status, t2.retry_after_s) == (S.FULL, 429, 20)
    out = {}
    th = _bg_acquire(sc, out, "g", "gideon", I, preemptible=False)
    _until(lambda: _n_waiting(sc, "gideon") == 1, what="gideon queued")
    sc.release(t1)
    th.join(2)
    assert out["g"].outcome == S.ADMITTED


def test_undeclared_caller_or_priority_fails_before_queueing():
    """Missing config table key -> fails before enqueueing. Name the Break: KeyError only after admission -> that ticket holds the slot forever."""
    sc = _sched()
    with pytest.raises(KeyError):
        sc.acquire("stranger", I, preemptible=False)
    with pytest.raises(ValueError):
        sc.acquire("work", "urgent", preemptible=False)
    assert sc.snapshot()["running"] == [] and sc.snapshot()["waiting"] == {}


def test_queue_wait_is_capped_then_503_with_retry_after():
    sc = _sched()
    hold = sc.acquire("gideon", I, preemptible=False)            # interactive holds it, nobody can preempt
    t0 = time.monotonic()
    t = sc.acquire("work", I, preemptible=True)
    waited = time.monotonic() - t0
    assert (t.outcome, t.status, t.retry_after_s) == (S.TIMEOUT, 503, 5)
    assert 0.5 <= waited < 3.0 and t.queue_wait_ms >= 500
    sc.release(hold)


def test_interactive_preempts_a_background_stream_and_gets_the_slot_at_once():
    """Name the Break: no preemption -> gideon waits until timeout; preempting without calling the disconnect callback -> the engine keeps computing (cut not called)."""
    sc = _sched()
    bg = sc.acquire("work", B, preemptible=True)
    cut = []
    bg.set_cancel(lambda: cut.append(1))
    t0 = time.monotonic()
    g = sc.acquire("gideon", I, preemptible=False)
    assert g.outcome == S.ADMITTED and time.monotonic() - t0 < 0.5
    assert bg.preempted and bg.outcome == S.PREEMPTED and bg.retry_after_s == 10 and bg.status == 503
    assert cut == [1]
    sc.release(bg)                                                # releasing the preempted one afterwards is harmless and admits no extra request
    assert [r["caller"] for r in sc.snapshot()["running"]] == ["gideon"]
    sc.release(g)


def test_preempted_before_connecting_cuts_as_soon_as_the_cancel_is_registered():
    sc = _sched()
    bg = sc.acquire("work", B, preemptible=True)
    g = sc.acquire("gideon", I, preemptible=False)
    assert bg.preempted and bg.wait_preempted(0) is True
    cut = []
    bg.set_cancel(lambda: cut.append(1))
    assert cut == [1]
    sc.release(g)


def test_a_non_stream_background_request_is_not_preempted():
    sc = _sched()
    bg = sc.acquire("work", B, preemptible=False)
    g = sc.acquire("gideon", I, preemptible=False)
    assert g.outcome == S.TIMEOUT and not bg.preempted
    sc.release(bg)


def test_round_robin_lets_the_other_caller_in_on_the_next_free_slot():
    """Name the Break: plain FIFO -> both of work's earlier requests go ahead of gideon."""
    sc = _sched(max_wait_s={I: 3.0, B: 3.0})
    hold = sc.acquire("work", B, preemptible=False)
    out, ths = {}, []
    ths.append(_bg_acquire(sc, out, "w2", "work", B, preemptible=False))
    _until(lambda: _n_waiting(sc) == 1, what="w2 queued")
    ths.append(_bg_acquire(sc, out, "w3", "work", B, preemptible=False))
    _until(lambda: _n_waiting(sc) == 2, what="w3 queued")
    ths.append(_bg_acquire(sc, out, "g", "gideon", B, preemptible=False))
    _until(lambda: _n_waiting(sc) == 3, what="g queued")
    sc.release(hold)
    _until(lambda: "g" in out, timeout=2, what="g admitted")
    assert out["g"].outcome == S.ADMITTED and "w2" not in out and "w3" not in out
    sc.release(out["g"])
    ths[0].join(2)
    assert out["w2"].outcome == S.ADMITTED and "w3" not in out      # FIFO within one caller
    sc.release(out["w2"])
    ths[1].join(2)
    assert out["w3"].outcome == S.ADMITTED
    sc.release(out["w3"])


def test_client_gone_while_queued_leaves_the_queue():
    sc = _sched(max_wait_s={I: 5.0, B: 5.0})
    hold = sc.acquire("gideon", I, preemptible=False)
    gone = threading.Event()
    out = {}
    th = _bg_acquire(sc, out, "w", "work", B, preemptible=True, client_gone=gone.is_set)
    _until(lambda: _n_waiting(sc, "work") == 1, what="w queued")
    gone.set()
    th.join(2)
    assert out["w"].outcome == S.GONE
    assert sc.snapshot()["waiting"] == {}
    sc.release(hold)


def test_close_ends_the_queue_at_once_and_refuses_later_arrivals():
    """Shutdown: queued requests get 503 at once (CLOSED), later ones the same; running ones untouched. Name the Break: queued ones wait out the limit -> red."""
    sc = _sched(max_wait_s={I: 30.0, B: 30.0})
    hold = sc.acquire("gideon", I, preemptible=False)
    out = {}
    th = _bg_acquire(sc, out, "w", "work", B, preemptible=True)
    _until(lambda: _n_waiting(sc, "work") == 1, what="w queued")
    assert sc.close(why="restart", retry_after_s=3) == 1
    th.join(2)
    assert (out["w"].outcome, out["w"].status, out["w"].retry_after_s, out["w"].why) == (S.CLOSED, 503, 3, "restart")
    late = sc.acquire("work", I, preemptible=False)
    assert (late.outcome, late.status, late.retry_after_s) == (S.CLOSED, 503, 3)
    assert [r["caller"] for r in sc.snapshot()["running"]] == ["gideon"]
    sc.release(hold)


# ═══════════ starvation protection ═══════════
def test_demand_episode_and_starvation_by_hand():
    """The timer uses the moment background itself "started waiting"; no arrival for gap = a new period."""
    assert S.demand_update(None, 100.0, 60) == (100.0, 100.0)
    assert S.demand_update((100.0, 130.0), 180.0, 60) == (100.0, 180.0)      # arrives again 50s later: same period
    assert S.demand_update((100.0, 130.0), 191.0, 60) == (191.0, 191.0)      # no arrival for 61s: new period
    assert S.starved(None, 999.0, pending=True, limit_s=300, gap_s=60) is False
    assert S.starved((100.0, 390.0), 399.0, pending=True, limit_s=300, gap_s=60) is False
    assert S.starved((100.0, 390.0), 400.0, pending=True, limit_s=300, gap_s=60) is True
    assert S.starved((100.0, 330.0), 400.0, pending=False, limit_s=300, gap_s=60) is False   # demand long gone


def test_running_background_of_a_starved_caller_is_not_a_victim():
    bg = _t(1, "work", B, started=10.0)
    assert S.pick_victims([bg], [_t(2, "gideon", I)], 0, {("work", B)}) == []
    assert S.pick_victims([bg], [_t(2, "gideon", I)], 0, set()) == [bg]


def test_a_protected_background_is_never_a_victim_even_after_its_caller_stops_starving():
    """Protection is a property of the ticket: starving at admission -> non-preemptible until done, even if the caller stops counting as starving afterwards."""
    bg = _t(1, "work", B, started=10.0)
    bg.protected = True
    assert S.pick_victims([bg], [_t(2, "gideon", I)], 0, set()) == []


def test_starved_background_is_picked_before_a_waiting_interactive():
    w, g = _t(1, "work", B), _t(2, "gideon", I)
    assert S.pick_next([w, g], {}, {("work", B)}) is w
    assert S.pick_next([w, g], {}, set()) is g


def test_demand_gap_outlasts_the_retry_cycle_it_has_to_bridge():
    """After a background rejection (full / queue timeout / preempted) the client comes back per Retry-After; the longest gap between two arrivals ≈ queue limit + the cap of the estimated
    Retry-After × (1 + jitter). Name the Break: setting `BG_DEMAND_GAP_S` shorter than that -> continually retried demand is cut into many periods
    and never reaches `BG_STARVATION_S`."""
    longest_ra = S.retry_after_estimate(1e9, floor_s=C.RETRY_AFTER_S[B], cap_s=C.RETRY_AFTER_MAX_S[B],
                                        jitter=C.RETRY_AFTER_JITTER, u=0.999999)
    cycle = C.QUEUE_WAIT_MAX_S[B] + max(longest_ra, C.PREEMPTED_RETRY_AFTER_S)
    assert C.BG_DEMAND_GAP_S > cycle
    assert C.BG_STARVATION_S > C.BG_DEMAND_GAP_S


def _offset_sched(**kw):
    off = [1000.0]                                                 # real time + a jumpable offset (queue timeouts must really elapse)
    d = dict(starvation_s=300.0, demand_gap_s=60.0, max_wait_s={I: 5.0, B: 0.3}, clock=lambda: time.monotonic() + off[0])
    d.update(kw)
    return _sched(**d), off


def test_interactive_queue_never_empty_still_lets_background_through_after_the_window():
    """Interactive is always running and always queued (the queue is never empty); background never gets admitted, so it is never preempted either.
    Name the Break: starvation timed from "being preempted" / starving background not put ahead of interactive / not protected once admitted / not reset when done -> red."""
    sc, off = _offset_sched()
    hold = sc.acquire("gideon", I, preemptible=False)              # interactive keeps holding the slot (non-preemptible)
    out = {}
    for _ in range(7):                                             # background arrives every 50s, never gets in (0.3s queue timeout)
        t = sc.acquire("work", B, preemptible=True)
        assert t.outcome == S.TIMEOUT and not t.preempted          # never admitted, hence never preempted
        off[0] += 50.0                                             # 350s total > 300s, and each gap < 60s: one demand period
    assert sc.snapshot()["starved"] == ["work"]
    th_g = _bg_acquire(sc, out, "g", "gideon", I, preemptible=False)   # when the slot frees, interactive is queued too
    _until(lambda: _n_waiting(sc, "gideon") == 1, what="g queued")
    th_w = _bg_acquire(sc, out, "w", "work", B, preemptible=True)
    _until(lambda: _n_waiting(sc, "work") == 1, what="w queued")
    sc.release(hold, done=True)                                    # slot freed: the starving background goes before queued interactive
    th_w.join(2)
    assert out["w"].outcome == S.ADMITTED and out["w"].protected
    assert "g" not in out and not out["w"].preempted              # interactive still queued; the protected background was not preempted by it
    sc.release(out["w"], done=True)                                # one background request finished -> reset, interactive goes next
    th_g.join(3)
    assert out["g"].outcome == S.ADMITTED
    sc.release(out["g"], done=True)
    bg = sc.acquire("work", B, preemptible=True)
    assert bg.outcome == S.ADMITTED and not bg.protected           # reset: an ordinary yielding background again
    sc.release(bg, done=True)


def test_starvation_expires_when_background_goes_quiet():
    """Background preempted once, then quiet for a long time (> gap). Name the Break: starvation state never expires -> the next background request is judged starving and non-preemptible."""
    sc, off = _offset_sched(max_wait_s={I: 0.3, B: 0.3})
    bg1 = sc.acquire("work", B, preemptible=True)
    g1 = sc.acquire("gideon", I, preemptible=False)
    assert bg1.preempted
    sc.release(bg1, done=False)                                    # the proxy calls this in finally for every ticket
    sc.release(g1, done=True)
    off[0] += 400.0                                                # > gap and > the starvation window
    bg2 = sc.acquire("work", B, preemptible=True)
    assert bg2.outcome == S.ADMITTED and not bg2.protected
    g2 = sc.acquire("gideon", I, preemptible=False)
    assert bg2.preempted and g2.outcome == S.ADMITTED
    sc.release(bg2, done=False)
    sc.release(g2, done=True)


def test_preempted_release_does_not_count_as_served_but_a_finished_one_does():
    """Name the Break: releasing a preempted ticket also resets -> background keeps getting preempted, the timer keeps restarting, never reaching the window."""
    sc, off = _offset_sched(max_wait_s={I: 0.3, B: 0.3})
    for _ in range(6):                                             # 1000, 1050 … 1250: preempted every time
        bg = sc.acquire("work", B, preemptible=True)
        g = sc.acquire("gideon", I, preemptible=False)
        assert bg.preempted
        sc.release(bg, done=False)
        sc.release(g, done=True)
        off[0] += 50.0
    bg = sc.acquire("work", B, preemptible=True)
    assert bg.protected                                            # 1300: not one served in 300s
    sc.release(bg, done=True)
    bg = sc.acquire("work", B, preemptible=True)
    assert not bg.protected                                        # one finished = reset
    sc.release(bg, done=True)


# ═══════════ Retry-After on rejection: estimated by position + staggered + jittered ═══════════
def test_retry_after_estimate_and_eta_by_hand():
    """Expected values computed by hand."""
    assert S.retry_after_estimate(3.0, floor_s=20, cap_s=120, jitter=0.0, u=0.5) == 20       # below the floor -> floor
    assert S.retry_after_estimate(90.4, floor_s=20, cap_s=120, jitter=0.0, u=0.5) == 90
    assert S.retry_after_estimate(500.0, floor_s=20, cap_s=120, jitter=0.0, u=0.5) == 120    # cap
    assert S.retry_after_estimate(80.0, floor_s=20, cap_s=120, jitter=0.25, u=0.0) == 60     # 80 × 0.75
    assert S.retry_after_estimate(80.0, floor_s=20, cap_s=120, jitter=0.25, u=1.0) == 100    # 80 × 1.25
    run = _t(1, "work", B, started=100.0)
    waiting = [_t(2, "work", B), _t(3, "gideon", I)]
    assert S.eta_s([run], waiting, {I: 3.0, B: 40.0}, now=110.0) == 30.0 + 40.0 + 3.0       # the running one has 30 left
    assert S.eta_s([_t(4, "work", B, started=0.0)], [], {I: 3.0, B: 40.0}, now=100.0) == 0.0  # overrun never counts negative
    assert S.stagger_eta(40.0, [130.0, 190.0, 50.0], now=100.0, hold_s=40.0) == 130.0        # 190 − 100 + 40
    assert S.stagger_eta(40.0, [50.0], now=100.0, hold_s=40.0) == 40.0                       # past times don't count


def test_simultaneous_rejections_are_told_to_come_back_staggered():
    """1 running, 4 queued time out together. Expected values by hand (40s per hold, cap 120, no jitter): the first ≈ what the running one has left (40 − a fraction of a second),
    then +40 each, the fourth hits the cap of 120. Name the Break: fixed Retry-After / not queued behind promised return times / reversed order -> red."""
    sc = _sched(caps={"work": 8, "gideon": 2, PROBE: 2}, max_wait_s={I: 0.3, B: 0.3},
                est_hold_s={I: 3.0, B: 40.0}, retry_after_max_s={I: 30, B: 120})
    hold = sc.acquire("work", B, preemptible=True)
    out, ths = {}, []
    for i in range(4):
        ths.append(_bg_acquire(sc, out, i, "work", B, preemptible=True))
        _until(lambda i=i: _n_waiting(sc, "work") + len([k for k in out if isinstance(k, int)]) == i + 1,
               what="request %d queued" % i)
    for th in ths:
        th.join(3)
    assert [out[i].outcome for i in range(4)] == [S.TIMEOUT] * 4
    ra = [out[i].retry_after_s for i in range(4)]
    assert 30 <= ra[0] <= 40 and abs(ra[1] - ra[0] - 40) <= 1 and abs(ra[2] - ra[1] - 40) <= 1 and ra[3] == 120, ra
    sc.release(hold)


def test_hold_estimate_follows_requests_that_actually_finished():
    """How long finished requests really held the slot -> moving average (α 0.3). Expected value by hand (initial 40, really held 10s): 40 + 0.3 × (10 − 40) = 31.
    Name the Break: not updated / preempted ones counted too -> red."""
    now = [1000.0]
    sc = _sched(est_hold_s={I: 3.0, B: 40.0}, clock=lambda: now[0])
    t = sc.acquire("work", B, preemptible=True)
    now[0] += 10.0
    sc.release(t, done=True)
    assert sc.snapshot()["est_hold_s"][B] == 31.0
    p = sc.acquire("work", B, preemptible=True)
    g = sc.acquire("gideon", I, preemptible=False)                 # preempts p
    now[0] += 5.0
    sc.release(p, done=True)
    sc.release(g, done=True)
    assert sc.snapshot()["est_hold_s"][B] == 31.0                  # the preempted one is not counted
    assert sc.snapshot()["est_hold_s"][I] == 3.6                   # 3 + 0.3 × (5 − 3)


# ═══════════ the caller's own queue budget ═══════════
def test_queue_budget_of_by_hand():
    assert C.queue_budget_of(None) == (None, "") and C.queue_budget_of("  ") == (None, "")
    assert C.queue_budget_of("0") == (0.0, "") and C.queue_budget_of("12.5") == (12.5, "")
    for bad in ("-1", "abc", "nan", "inf"):
        v, err = C.queue_budget_of(bad)
        assert v is None and C.QUEUE_BUDGET_HEADER in err, bad


def test_queue_budget_cannot_lengthen_the_wait():
    sc = _sched()                                                   # limit 0.6s
    hold = sc.acquire("gideon", I, preemptible=False)
    t0 = time.monotonic()
    t = sc.acquire("work", I, preemptible=True, wait_cap_s=30.0)
    assert t.outcome == S.TIMEOUT and time.monotonic() - t0 < 10.0     # limit 0.6s; extending it would take 30s
    sc.release(hold)


# ═══════════ the proxy's error envelope (pure functions) ═══════════
def test_busy_error_body_uses_the_routes_own_shape_and_carries_the_reason():
    """Name the Break: error body without `reason` (clients map it to stop_reason) / OpenAI envelope on the Anthropic path -> red."""
    oa = PX.busy_error_body("/v1/chat/completions", message="m", status=429, retry_after_s=5, reason="queue_full")
    assert oa == {"error": {"message": "rate limit exceeded (HTTP 429, retry after 5s): m", "type": "rate_limit_error",
                            "code": 429, "retry_after": 5, "reason": "queue_full"}}
    an = PX.busy_error_body("/v1/messages", message="m", status=503, retry_after_s=20, reason="queue_timeout")
    assert an == {"type": "error", "error": {"type": "overloaded_error",
                                             "message": "overloaded (HTTP 503, retry after 20s): m",
                                             "retry_after": 20, "reason": "queue_timeout"}}


def test_stream_error_event_survives_a_half_written_upstream_event():
    """Name the Break: not emitting an empty event boundary first -> on a cut, the engine's half event and this one stick together and the client can parse neither."""
    half = b'data: {"choices":[{"delta":{"content":"\xe4'
    ev = PX.stream_error_event("/v1/chat/completions", message="m", status=503, retry_after_s=10, reason="preempted")
    parsed = []
    for e in (half + ev).split(b"\n\n"):
        for ln in e.split(b"\n"):
            if ln.startswith(b"data: "):
                try:
                    parsed.append(json.loads(ln[6:]))
                except ValueError:
                    pass
    assert parsed == [{"error": {"message": "overloaded (HTTP 503, retry after 10s): m", "type": "overloaded_error",
                                 "code": 503, "retry_after": 10, "reason": "preempted"}}]
    anth = PX.stream_error_event("/v1/messages", message="m", status=503, retry_after_s=10, reason="restarting")
    lines = anth.split(b"\n")
    assert b"event: error" in lines
    data = json.loads([ln for ln in lines if ln.startswith(b"data: ")][0][6:])
    assert data == {"type": "error", "error": {"type": "overloaded_error",
                                               "message": "overloaded (HTTP 503, retry after 10s): m",
                                               "retry_after": 10, "reason": "restarting"}}


#: Patterns recognized by clients that decide retries by **message text** (independent source: the items relevant to this proxy in Pi 1.4.0 `pi-ai/dist/utils/retry.js` RETRYABLE_PROVIDER_ERROR_PATTERN,
#: copied verbatim; ⛔ never derived from the code under test).
_TEXT_RETRY_RE = re.compile(r"overloaded|rate.?limit|too many requests|(?<![a-z0-9])(?:429|500|502|503|504)(?![a-z0-9])", re.I)


def test_proxy_errors_are_retryable_for_clients_that_only_read_the_message_text():
    """Pi decides retryability from the message text only; a message without a recognized English tag (e.g. a plain Chinese "preempted by interactive") => judged non-retryable and the agent session ends with an error.
    Name the Break: busy_error_body / stream_error_event not wrapped by client_message -> red."""
    why = "被交互档请求抢占(后台活让路)"   # Chinese on purpose: client_message must add an English retry tag to any message text
    for st in (429, 503):
        body = PX.busy_error_body("/v1/chat/completions", message=why, status=st, retry_after_s=10, reason="preempted")
        assert _TEXT_RETRY_RE.search(body["error"]["message"]) and why in body["error"]["message"]
        anth = PX.busy_error_body("/v1/messages", message=why, status=st, retry_after_s=10, reason="preempted")
        assert _TEXT_RETRY_RE.search(anth["error"]["message"])
    for route in ("/v1/chat/completions", "/v1/responses", "/v1/messages"):
        ev = PX.stream_error_event(route, message=why, status=503, retry_after_s=10, reason="preempted")
        data = [ln[6:] for ln in ev.split(b"\n") if ln.startswith(b"data: ")]
        msg = json.loads(data[0])["error"]["message"]
        assert _TEXT_RETRY_RE.search(msg) and why in msg


def test_cut_notice_table_by_hand():
    """Pure function: when to emit, and what (including the machine-readable reason). Expected values hand-written."""
    base = dict(finished=False, disconnected=False, preempted=False, closing=False, sse=True, errored=False)
    assert PX.cut_notice(**{**base, "finished": True}) == ("", 0, "")
    assert PX.cut_notice(**{**base, "disconnected": True}) == ("", 0, "")
    assert PX.cut_notice(**{**base, "preempted": True, "preempt_why": "cut", "preempt_retry_after_s": 10}) == \
        ("cut", 10, "preempted")
    assert PX.cut_notice(**{**base, "closing": True}) == (PX.RESTART_WHY, 3, "restarting")
    assert PX.cut_notice(**base) == (PX.ENGINE_CUT_WHY, 30, "engine_cut")
    assert PX.cut_notice(**{**base, "errored": True}) == ("", 0, "")        # the engine already reported an error: don't stack another
    assert PX.cut_notice(**{**base, "sse": False}) == ("", 0, "")
    assert PX.stream_errored(b'data: {"x": 1}\n\ndata: {"error": "boom"}\n\n') is True
    assert PX.stream_errored(b'event: error\ndata: {"type": "error"}\n\n') is True
    assert PX.stream_errored(b'data: {"choices": []}\n\n') is False
    assert PX.stream_errored(b'data: {"error": "bo') is False             # a half event doesn't count


def test_stream_finished_matches_whole_end_lines_not_text_inside_the_answer():
    """Name the Break: substring matching -> an answer body that contains "[DONE]" / "message_stop" makes a preempted stream look finished (no error event sent)."""
    inside = b'data: {"choices":[{"delta":{"content":"the job is [DONE] and message_stop"}}]}\n\n'
    assert PX.stream_finished(inside) is False
    assert PX.stream_finished(inside + b"data: [DONE]\n\n") is True
    assert PX.stream_finished(b"event: message_stop\r\ndata: {\"type\":\"message_stop\"}\r\n\r\n") is True
    assert PX.stream_finished(b"event: response.completed\ndata: {}\n\n") is True
    assert PX.stream_finished(b"") is False


def test_generation_paths_are_exactly_the_engine_bound_ones():
    """Name the Break: a path missing from the generation paths (e.g. the Anthropic-shape /v1/messages) -> that request bypasses the scheduler straight into the engine."""
    want = {"/v1/chat/completions", "/chat/completions", "/v1/completions", "/completions", "/v1/messages",
            "/messages", "/v1/responses", "/responses"}
    assert set(C.GENERATION_PATHS) == want
    assert want <= set(C.FORWARD_PATHS)


# ═══════════ end to end through the proxy (serial fake engine) ═══════════
# ═══════════ batch priority (agent sessions go before bulk summaries) ═══════════
BT = "batch"                                           # hand-written: the priority name callers must copy


def _sched3(**kw):
    d = dict(slots=1, caps={"work": 3, "gideon": 2, PROBE: 2}, max_wait_s={I: 0.6, B: 0.6, BT: 0.6},
             retry_after_s={I: 5, B: 20, BT: 20}, retry_after_max_s={I: 30, B: 120, BT: 120},
             est_hold_s={I: 1.0, B: 1.0, BT: 1.0}, jitter=0.0)
    d.update(kw)
    return S.Scheduler(**d)


def test_pick_next_puts_batch_behind_background_and_a_starved_batch_in_front():
    """Name the Break: batch ordered before background / at the same level as background (agent sessions queue behind batch again) / starving batch not moved forward."""
    w_bt, w_bg, g_i = _t(1, "work", BT), _t(2, "work", B), _t(3, "gideon", I)
    assert S.pick_next([w_bt, w_bg], {}) is w_bg
    assert S.pick_next([w_bt, w_bg, g_i], {}) is g_i
    assert S.pick_next([w_bt, w_bg, g_i], {}, {("work", BT)}) is w_bt
    assert S.pick_next([w_bt, w_bg, g_i], {}, {("work", B)}) is w_bg, "starvation is per 'caller × priority': starving background doesn't drag batch along"


def test_background_preempts_a_running_batch_stream_but_never_the_other_way():
    """Name the Break: background can't preempt batch (agent sessions still hit queue timeouts) / batch preempts background instead / same-priority preemption / background preempted before batch."""
    bt = _t(1, "work", BT, started=10.0)
    bg = _t(2, "gideon", B, started=11.0)
    assert S.pick_victims([bt], [_t(3, "work", B)], 0) == [bt]
    assert S.pick_victims([bg], [_t(3, "work", BT)], 0) == []
    assert S.pick_victims([bt], [_t(3, "gideon", BT)], 0) == []
    assert S.pick_victims([bt, bg], [_t(3, "gideon", I)], 0) == [bt], "interactive preempts the latest priority (batch) first, least wasted work"
    assert S.pick_victims([bt, bg], [_t(3, "gideon", I), _t(4, "gideon", I)], 0) == [bt, bg]
    assert S.pick_victims([bt], [_t(3, "work", B)], 0, {("work", BT)}) == [], "a starving pair's running requests are not preempted"
    assert S.can_preempt(B, BT) and S.can_preempt(I, BT) and not S.can_preempt(BT, B) and not S.can_preempt(B, B)


def test_agent_turn_gets_the_slot_at_once_while_a_batch_stream_runs():
    """Original bug: a batch request holds the slot 40–60s and a same-priority agent request queues out at 15s with 503. Now an agent (background) request arrives -> the batch one is preempted on the spot and
    the agent gets in immediately; the batch one gets 503 + Retry-After (comes back per Retry-After, not lost). Name the Break: background can't preempt batch -> 503 only at the queue limit."""
    sc = _sched3(max_wait_s={I: 3.0, B: 3.0, BT: 3.0})
    bt = sc.acquire("work", BT, preemptible=True)
    cut = []
    bt.set_cancel(lambda: cut.append(1))
    t0 = time.monotonic()
    a = sc.acquire("work", B, preemptible=True)
    assert a.outcome == S.ADMITTED and time.monotonic() - t0 < 0.5
    assert bt.preempted and bt.status == 503 and bt.retry_after_s == C.PREEMPTED_RETRY_AFTER_S and cut == [1]
    sc.release(bt)
    t1 = time.monotonic()
    late = sc.acquire("work", BT, preemptible=True)                 # batch can't preempt a running agent request: queues to the limit, 503
    assert late.outcome == S.TIMEOUT and time.monotonic() - t1 >= 2.5 and not a.preempted
    sc.release(a)


def test_starvation_is_counted_per_caller_and_priority():
    """Starvation counts per "caller × priority": a caller's batch keeps getting preempted by its own agent, and after `BG_STARVATION_S` it is granted one (non-preemptible) --
    the moment it qualifies, it comes back and preempts the running agent request (starving pairs may preempt non-interactive).
    Name the Break: counting per caller (work's background finishing resets batch's starvation timer too / batch never counts as starving)."""
    clock = [0.0]
    sc = _sched3(starvation_s=100.0, demand_gap_s=50.0, clock=lambda: clock[0],
                 max_wait_s={I: 0.0, B: 0.0, BT: 0.0})
    bt = sc.acquire("work", BT, preemptible=True)                    # batch demand starts at 0s
    a = sc.acquire("work", B, preemptible=True)                      # the agent takes the slot
    assert bt.preempted
    for k in range(1, 4):                                            # batch comes back every 30s per Retry-After, the agent keeps holding the slot
        clock[0] = 30.0 * k
        r = sc.acquire("work", BT, preemptible=True)
        assert r.outcome == S.TIMEOUT
    sc.release(a, done=True)                                         # the agent round finishes: resets only its own (work, background) timer
    a2 = sc.acquire("work", B, preemptible=True)                     # the next agent round takes the slot
    snap = sc.snapshot()
    assert snap["bg_waiting_s"].get("work/batch") == 90.0 and "work" in snap["bg_waiting_s"], snap
    clock[0] = 121.0
    assert sc.snapshot()["starved"] == ["work/batch"]
    got = sc.acquire("work", BT, preemptible=True)
    assert got.outcome == S.ADMITTED and got.protected and a2.preempted
    sc.release(a2, done=False)
    sc.release(got, done=True)
    assert sc.snapshot()["starved"] == [] and "work/batch" not in sc.snapshot()["bg_waiting_s"]


# ═══════════ starving pairs must be able to preempt (friday 2026-12-02: work/batch starved for 11 minutes) ═══════════
def test_a_starved_waiter_preempts_a_running_lower_or_higher_non_interactive_stream_by_hand():
    """A starving pair = ahead of interactive; if it only waited for a free slot, a background stream holding the slot for minutes would make it queue to the limit and leave. Expected values hand-written.
    Name the Break: starving pairs don't preempt (the old `continue`) / starving pairs preempt interactive too / preempt non-streaming / preempt protected / preempt "shielded by debt" -> red."""
    g_bg = _t(1, "gideon", B, started=10.0)
    hungry = {("work", BT)}
    w_bt = _t(5, "work", BT)
    assert S.pick_victims([g_bg], [w_bt], 0, hungry) == [g_bg]
    assert S.preemptions([g_bg], [w_bt], 0, hungry) == [(g_bg, w_bt)]
    assert S.pick_victims([g_bg], [w_bt], 0) == [], "a non-starving batch still can't preempt background"
    assert S.pick_victims([_t(2, "gideon", I, started=10.0)], [w_bt], 0, hungry) == [], "interactive is never preempted"
    assert S.pick_victims([_t(3, "gideon", B, preemptible=False, started=10.0)], [w_bt], 0, hungry) == []
    prot = _t(4, "gideon", B, started=10.0)
    prot.protected = True
    assert S.pick_victims([prot], [w_bt], 0, hungry) == []
    sh = _t(6, "gideon", B, started=10.0)
    sh.shielded = True
    assert S.pick_victims([sh], [w_bt], 0, hungry) == [], "debt-shielded requests are not preempted by starving pairs"
    assert S.pick_victims([sh], [_t(7, "gideon", I)], 0) == [sh], "debt only blocks starving pairs; interactive still preempts"
    assert S.pick_victims([g_bg], [w_bt], 1, hungry) == [], "no preemption with a free slot"
    assert S.can_preempt_hungry(g_bg) and not S.can_preempt_hungry(_t(8, "x", I))


def test_come_back_by_the_moment_the_episode_turns_starved_by_hand():
    """Expected values by hand. Name the Break: not capped / rounded down (comes back a fraction of a second short of qualifying) / capped even when already starving -> red."""
    assert S.come_back_by(120, (1000.0, 1200.0), 1250.0, 300.0) == 50          # threshold reached at 1300
    assert S.come_back_by(120, (1000.0, 1200.0), 1249.5, 300.0) == 51          # 50.5 -> rounded up
    assert S.come_back_by(30, (1000.0, 1200.0), 1250.0, 300.0) == 30           # already comes back earlier
    assert S.come_back_by(120, (1000.0, 1200.0), 1300.0, 300.0) == 120         # already full: unchanged
    assert S.come_back_by(120, None, 1250.0, 300.0) == 120
    assert S.come_back_by(120, (1000.0, 1000.0), 1299.9, 300.0) == 1


def _incident_sched(events):
    off = [1000.0]
    sc = _sched3(caps={"work": 8, "gideon": 8, PROBE: 2}, starvation_s=300.0, demand_gap_s=180.0,
                 max_wait_s={I: 0.3, B: 0.3, BT: 0.3},
                 est_hold_s={I: 3.0, B: 600.0, BT: 50.0}, clock=lambda: time.monotonic() + off[0],
                 on_event=events.append)
    return sc, off


def test_starved_batch_gets_the_slot_while_a_long_background_stream_never_lets_go():
    """The friday 2026-12-02 incident (reconstructed from usage logs): one Gideon background stream held the slot 7–10 minutes; work/batch came back every 1–2 minutes, queued to the limit and left;
    after 300s it came back while the long stream still held the slot -- the old "starving pairs only wait for a free slot, never preempt" => timed out again, never caught up (alert firing for 11 minutes).
    Now: after the threshold it comes back, preempts the background stream and is admitted protected; the next gideon/background request preempted by starvation is "shielded by debt" (not starved out repeatedly).
    Name the Break: starving pairs don't preempt -> request 6 TIMEOUT; preempting without protection / without recording debt / reason not mentioning starvation -> red."""
    events = []
    sc, off = _incident_sched(events)
    g = sc.acquire("gideon", B, preemptible=True)                    # long stream: holds on and never lets go
    cut = []
    g.set_cancel(lambda: cut.append(1))
    for _ in range(5):                                               # 1000 … 1240: comes back every 60s, never gets in
        t = sc.acquire("work", BT, preemptible=True)
        assert t.outcome == S.TIMEOUT
        off[0] += 60.0
    assert sc.snapshot()["starved"] == ["work/batch"]                # 1300: 300s reached
    got = sc.acquire("work", BT, preemptible=True)
    assert got.outcome == S.ADMITTED and got.protected and got.queue_wait_ms < 250
    assert g.preempted and cut == [1] and g.retry_after_s == C.PREEMPTED_RETRY_AFTER_S
    assert "starving" in g.why and "work/batch" in g.why
    # batch got the slot = being served, not starving; the preempted gideon long stream's timer is not reset (nothing finished since 1000) => now it counts as starving
    assert sc.snapshot()["starved"] == ["gideon"]
    sc.release(g, done=False)
    sc.release(got, done=True)                                       # batch finished one: this demand period reset
    assert sc.snapshot()["bg_waiting_s"].get("work/batch") is None
    g2 = sc.acquire("gideon", B, preemptible=True)                   # long stream reruns: both starvation-protected and in debt
    assert g2.outcome == S.ADMITTED and g2.shielded and g2.protected
    kinds = [(e["event"], e.get("caller"), e.get("priority")) for e in events]
    assert kinds.index(("starve_start", "work", BT)) < kinds.index(("preempt", "gideon", B)) \
        < kinds.index(("starve_end", "work", BT))
    pre = next(e for e in events if e["event"] == "preempt")
    assert (pre["by_caller"], pre["by_priority"], pre["by_hunger"]) == ("work", BT, True) and pre["held_s"] >= 300.0
    end = next(e for e in events if e["event"] == "starve_end")
    assert end["why"] == "admitted" and end["waited_s"] >= 300.0
    pre_at = next(i for i, e in enumerate(events) if e["event"] == "preempt")
    assert not any(e["event"] == "starve_start" and e["caller"] == "gideon" for e in events[:pre_at]), \
        "a pair continuously holding the slot is not starving (otherwise it becomes the non-preemptible 'catching up' pair)"
    adm = [e for e in events if e["event"] == "admit"]
    assert [(e["caller"], e["protected"], e["shielded"]) for e in adm] == [
        ("gideon", False, False), ("work", True, False), ("gideon", True, True)]
    off[0] += 60.0                                                   # another starvation round: the debt-shielded one is no longer starved out
    for _ in range(6):
        sc.acquire("work", BT, preemptible=True)
        off[0] += 55.0
    late = sc.acquire("work", BT, preemptible=True)
    assert late.outcome == S.TIMEOUT and not g2.preempted
    sc.release(g2, done=True)


def test_a_queued_request_that_turns_starved_while_waiting_takes_the_slot_at_once():
    """Crossing the threshold while queued (nobody arrives or leaves): re-ranked on the spot and gets the slot. Name the Break: starvation checked only on acquire / release -> queues to the limit and times out."""
    events = []
    sc, off = _incident_sched(events)
    sc.max_wait_s[BT] = 30.0
    g = sc.acquire("gideon", B, preemptible=True)
    for step in (0.0, 150.0):                                         # 1000: demand starts; arrives again at 1150 (same period, gap < gap_s)
        off[0] += step
        assert sc.acquire("work", BT, preemptible=True, wait_cap_s=0.0).outcome == S.TIMEOUT
    off[0] += 140.0
    out = {}
    th = _bg_acquire(sc, out, "w", "work", BT, preemptible=True)      # 1290: 10s short; queue limit at 1320
    _until(lambda: _n_waiting(sc, "work") == 1, what="w queued")
    off[0] += 11.0                                                    # reaches the threshold while queued (far from the queue limit)
    th.join(3)
    assert "w" in out and out["w"].outcome == S.ADMITTED and out["w"].protected and g.preempted
    sc.release(g)
    sc.release(out["w"], done=True)


def test_rejected_batch_is_told_to_come_back_when_it_turns_starved():
    """Retry-After on rejection is no later than the moment this demand period hits the threshold. Expected by hand: demand from 1000, rejected at 1250, hold estimate says 120s, capped to 50.
    Name the Break: not capped -> comes back at 1370, the long stream in between may just have finished and someone else got the slot."""
    events = []
    sc, off = _incident_sched(events)
    g = sc.acquire("gideon", B, preemptible=True)
    sc.acquire("work", BT, preemptible=True)                           # 1000
    off[0] += 150.0
    sc.acquire("work", BT, preemptible=True)                           # 1150 (same period)
    off[0] += 100.0
    t = sc.acquire("work", BT, preemptible=True)                       # 1250
    assert t.outcome == S.TIMEOUT and t.retry_after_s in (50, 51), t.retry_after_s   # counted from 1250 + the 0.3s queue time
    ev = [e for e in events if e["event"] == "timeout"][-1]
    assert ev["retry_after_s"] == t.retry_after_s and ev["caller"] == "work"
    sc.release(g)


def test_the_slot_freed_by_a_preemption_goes_to_the_one_it_was_freed_for():
    """Review round 1 #1/#2: the preempted pair still has one queued whose demand is long past the threshold -- before the preemption it was "being served" so not starving; at the preemption it "becomes starving".
    If admission recomputed starvation and re-picked, the slot would go to this sibling (with protection), and the interactive request it was preempted for would queue out instead, wasting a killed long stream.
    Name the Break: recompute starvation then pick_next after preempting -> g2 gets the slot, interactive TIMEOUT -> red."""
    events = []
    sc, off = _incident_sched(events)
    sc.max_wait_s[B] = 30.0
    g_long = sc.acquire("gideon", B, preemptible=True)                # 1000: gideon/background demand period starts
    off[0] += 150.0
    assert sc.acquire("gideon", B, preemptible=True, wait_cap_s=0.0).outcome == S.TIMEOUT   # 1150: same period (gap < gap_s)
    off[0] += 140.0
    out = {}
    th = _bg_acquire(sc, out, "g2", "gideon", B, preemptible=True)    # 1290: its sibling queues (queue limit at 1320)
    _until(lambda: _n_waiting(sc, "gideon") == 1, what="g2 queued")
    off[0] += 20.0                                                    # 1310: the pair is past the threshold, but one is running = not starving
    assert sc.snapshot()["starved"] == []
    i = sc.acquire("gideon", I, preemptible=False)
    assert g_long.preempted and i.outcome == S.ADMITTED, (i.outcome, out)
    assert "g2" not in out and sc.snapshot()["starved"] == ["gideon"]  # only now does the sibling count as starving: first in line, waits for interactive to finish
    sc.release(g_long)
    sc.release(i, done=True)
    th.join(3)
    assert out["g2"].outcome == S.ADMITTED and out["g2"].protected
    sc.release(out["g2"], done=True)


def test_a_long_request_redone_after_a_hunger_preemption_is_not_preempted_again():
    """Review round 1 #4: with debt tracked as "the next request", a short request of the same pair gets in first and uses it up, and the long one is preempted by the next starvation round when rerun -- once per window,
    so requests that hold the slot longer than the threshold never finish (Gideon's 7–10 minute kind). Debt here covers a period: everything admitted in it is protected until done.
    Name the Break: debt used up at admission / window counted too short from the preemption -> the rerun long stream is starved out after 1630 -> red."""
    events = []
    sc, off = _incident_sched(events)
    g_long = sc.acquire("gideon", B, preemptible=True)                # 1000
    for _ in range(5):                                                # 1000 … 1240: batch never gets in
        assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
        off[0] += 60.0
    bt = sc.acquire("work", BT, preemptible=True)                     # 1300: starved enough, preempts the long stream
    assert bt.outcome == S.ADMITTED and g_long.preempted
    sc.release(g_long)
    for _ in range(4):                                                # the long stream's client comes back per Retry-After while protected batch holds the slot: can't get in
        off[0] += 50.0
        assert sc.acquire("gideon", B, preemptible=True).outcome == S.TIMEOUT
    sc.release(bt, done=True)                                         # 1500: this batch request held the slot 200s
    short = sc.acquire("gideon", B, preemptible=True)                 # a short request of the same pair gets in first
    assert short.shielded
    off[0] += 5.0
    sc.release(short, done=True)                                      # 1505: finished -- gideon/background demand period reset
    redo = sc.acquire("gideon", B, preemptible=True)                  # the long one reruns (needs another 600s); already past "preemption + gap"
    assert redo.outcome == S.ADMITTED and redo.shielded and not redo.protected
    for _ in range(12):                                               # 1555 … 2105: batch starves another round (this period from 1555), past the threshold
        off[0] += 50.0
        assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    assert "work/batch" in sc.snapshot()["starved"] and not redo.preempted
    off[0] += 50.0
    sc.release(redo, done=True)                                       # 2155: the rerun long stream finished
    late = sc.acquire("work", BT, preemptible=True)
    assert late.outcome == S.ADMITTED and late.protected              # slot free and it is starving: admitted on the spot
    sc.release(late, done=True)
    assert sum(1 for e in events if e["event"] == "preempt" and e["by_hunger"]) == 1


def test_a_hungry_waiter_that_could_preempt_by_rank_anyway_leaves_no_debt():
    """Starving background preempts running batch: allowed by priority anyway => not "due to starvation", no debt recorded (otherwise the batch pair gets an undeserved protection period).
    Name the Break: by_hunger only checks "is the preemptor starving" -> event recorded as starvation-driven, batch's next request shielded -> red."""
    events = []
    sc, off = _incident_sched(events)
    sc.max_wait_s[B] = 0.0
    bt = sc.acquire("work", BT, preemptible=True)                     # 1000: batch holds the slot
    g = sc.acquire("gideon", B, preemptible=True)                     # background preempts it (by priority)
    assert bt.preempted and g.outcome == S.ADMITTED
    sc.release(bt)
    sc.release(g, done=True)
    g0 = sc.acquire("gideon", I, preemptible=False)                   # interactive holds the slot: no gideon/background gets in
    for _ in range(7):
        assert sc.acquire("gideon", B, preemptible=True).outcome == S.TIMEOUT
        off[0] += 50.0
    sc.release(g0, done=True)
    bt2 = sc.acquire("work", BT, preemptible=True)
    off[0] += 1.0
    hungry_bg = sc.acquire("gideon", B, preemptible=True)             # starving background preempts batch: allowed by priority anyway
    assert bt2.preempted and hungry_bg.outcome == S.ADMITTED and hungry_bg.protected
    pre = [e for e in events if e["event"] == "preempt"]
    assert [e["by_hunger"] for e in pre] == [False, False]
    sc.release(bt2)
    sc.release(hungry_bg, done=True)
    assert not sc.acquire("work", BT, preemptible=True).shielded


def test_a_waiter_past_its_deadline_does_not_preempt_on_the_way_out():
    """Review round 1 #3: when queue deadline and starvation happen together, a wait loop that re-ranks before checking the deadline lets a request already due for 503 kill a running stream.
    Name the Break: no deadline check before re-ranking -> it gets admitted and g is preempted -> red."""
    events = []
    sc, off = _incident_sched(events)
    sc.max_wait_s[BT] = 5.0
    g = sc.acquire("gideon", B, preemptible=True)
    for step in (0.0, 150.0):
        off[0] += step
        assert sc.acquire("work", BT, preemptible=True, wait_cap_s=0.0).outcome == S.TIMEOUT
    off[0] += 140.0
    out = {}
    th = _bg_acquire(sc, out, "w", "work", BT, preemptible=True)      # 1290: queue limit at 1295
    _until(lambda: _n_waiting(sc, "work") == 1, what="w queued")
    off[0] += 20.0                                                    # 1310: both starved enough and past the queue limit
    th.join(3)
    assert out["w"].outcome == S.TIMEOUT and not g.preempted
    sc.release(g)


def test_retry_after_is_not_shortened_while_the_pair_has_a_request_running():
    """Review round 1 #25: this pair has one running = being served, it won't count as starving at that moment either; shortening Retry-After only wastes a round trip.
    Expected by hand: one batch running (estimated hold 600s, 250s elapsed, 350s left -> cap 120), the same pair's second request rejected at 1250 -> 120, not capped to 50."""
    events = []
    sc, off = _incident_sched(events)
    sc.max_wait_s[BT] = 0.0
    sc._hold[BT] = 600.0
    bt = sc.acquire("work", BT, preemptible=True)                     # 1000
    off[0] += 150.0
    assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT    # 1150 (same period)
    off[0] += 100.0
    t = sc.acquire("work", BT, preemptible=True)                      # 1250
    assert t.outcome == S.TIMEOUT and t.retry_after_s == 120, t.retry_after_s
    sc.release(bt)


def test_the_debt_outlives_a_late_redo_and_short_siblings_until_a_protected_run_pays_it_back():
    """Review round 2 #3/#4 (shape p5): a long stream is starved out after only 200s; its protected preemptor holds 400s, and two 90s short siblings of the same pair get in first and finish
    (resetting this pair's demand timer); the long stream's rerun is admitted only at 1780 -- debt tracked as "a window since preemption" has long expired, so it is starved out again by the next round, never finishing.
    Now debt follows "has the lost work been made up": short siblings (90s < 200s lost) can't repay it, the rerun stays protected; only after it runs fully is the debt cleared.
    Name the Break: debt by time window / cleared by any finished request -> GL2 unprotected and starved out -> red."""
    events = []
    sc, off = _incident_sched(events)
    off[0] = 800.0
    i0 = sc.acquire("gideon", I, preemptible=False)                  # interactive holds the slot: batch can't get in
    off[0] = 850.0
    assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1000.0
    sc.release(i0, done=True)
    gl = sc.acquire("gideon", B, preemptible=True)                   # long stream (needs 600s)
    assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1140.0
    assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1200.0
    bt = sc.acquire("work", BT, preemptible=True)                    # starved enough: preempts the long stream after only 200s
    assert bt.protected and gl.preempted
    sc.release(gl)
    for at in (1250.0, 1350.0, 1450.0, 1550.0):                      # the long stream's client keeps coming back, can't get in
        off[0] = at
        assert sc.acquire("gideon", B, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1600.0
    sc.release(bt, done=True)
    for _ in range(2):                                               # two 90s short siblings get in first and finish
        sib = sc.acquire("gideon", B, preemptible=True)
        assert sib.outcome == S.ADMITTED and sib.shielded
        off[0] += 90.0
        sc.release(sib, done=True)
    gl2 = sc.acquire("gideon", B, preemptible=True)                  # 1780: rerun
    assert gl2.outcome == S.ADMITTED and gl2.shielded and not gl2.protected
    for at in (1800.0, 1950.0, 2100.0, 2250.0):                      # batch starves another round (qualifies from 2100) but can't preempt the protected rerun
        off[0] = at
        assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    assert not gl2.preempted
    off[0] = 2380.0
    sc.release(gl2, done=True)                                       # ran the full 600s ≥ the 200s lost: debt cleared
    nxt = sc.acquire("gideon", B, preemptible=True)
    assert not nxt.shielded
    sc.release(nxt, done=True)


def test_a_long_request_preempted_seconds_in_is_not_paid_back_by_short_siblings():
    """Review round 2 p5: a long stream is starved out only 2s after admission (2s lost), and three 90s short siblings of the same pair queue before its rerun. Clearing debt by comparing only lost time =>
    the first short sibling clears it, the rerun is unprotected and preempted at its start in the next round -- never finishing. Now clearing requires a protected request to run max(lost time, starvation threshold).
    Name the Break: clearing compares only lost time -> GL rerun unprotected, preempted at 1660 -> red."""
    events = []
    sc, off = _incident_sched(events)
    ga = sc.acquire("gideon", B, preemptible=True)                   # 1000: an earlier 300s one
    assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1150.0
    assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1299.0
    sc.release(ga, done=True)
    gl = sc.acquire("gideon", B, preemptible=True)                   # long stream (needs 600s) just admitted
    off[0] = 1301.0
    bt = sc.acquire("work", BT, preemptible=True)                    # batch starved enough: preempts the long stream after only 2s
    assert bt.protected and gl.preempted
    sc.release(gl)
    off[0] = 1311.0
    assert sc.acquire("gideon", B, preemptible=True).outcome == S.TIMEOUT
    off[0] = 1351.0
    sc.release(bt, done=True)
    for _ in range(3):                                               # three 90s short siblings: can't repay the debt
        sib = sc.acquire("gideon", B, preemptible=True)
        assert sib.outcome == S.ADMITTED and sib.shielded
        off[0] += 90.0
        sc.release(sib, done=True)
    gl2 = sc.acquire("gideon", B, preemptible=True)                  # 1621: long stream rerun, still protected
    assert gl2.outcome == S.ADMITTED and gl2.shielded
    for at in (1660.0, 1810.0, 1960.0, 2110.0):                      # batch starves another round but can't preempt it
        off[0] = at
        assert sc.acquire("work", BT, preemptible=True).outcome == S.TIMEOUT
    assert not gl2.preempted
    off[0] = 2221.0
    sc.release(gl2, done=True)
    assert sum(1 for e in events if e["event"] == "preempt") == 1


def test_preempting_a_long_runner_keeps_its_pairs_clock():
    """Review round 2 #12: a background stream that ran 400s (> `demand_gap_s`) is preempted by interactive -- its "latest arrival" is still 400s ago;
    if not refreshed, the demand period is treated as "long gone" at the preemption and cleared, and the retry starts from zero. Name the Break: latest arrival not refreshed on preemption -> starved is empty -> red."""
    events = []
    sc, off = _incident_sched(events)
    gl = sc.acquire("gideon", B, preemptible=True)                   # 1000
    off[0] += 400.0
    i = sc.acquire("work", I, preemptible=False)                     # 1400: interactive preempts it
    assert gl.preempted and i.outcome == S.ADMITTED
    snap = sc.snapshot()
    assert snap["starved"] == ["gideon"] and snap["bg_waiting_s"]["gideon"] >= 400.0, snap
    sc.release(gl)
    sc.release(i, done=True)


def test_one_hungry_pair_jumps_the_rank_for_one_slot_and_the_handoff_follows_round_robin_by_hand():
    """Review round 2 #9/#10 (pure function): a starving pair with two queued preempts across priorities only one at a time; beneficiaries follow `pick_next` order (round-robin within a priority),
    not ticket number. Name the Break: every starving request preempts across priorities -> two preempted; beneficiaries by seq -> a first (work was just admitted) -> red."""
    r1, r2 = _t(1, "gideon", B, started=10.0), _t(2, "gideon", B, started=20.0)
    w1, w2 = _t(3, "work", BT), _t(4, "work", BT)
    assert [v for v, _ in S.preemptions([r1, r2], [w1, w2], 0, {("work", BT)})] == [r2]
    a, b = _t(5, "work", I), _t(6, "gideon", I)
    got = S.preemptions([r1], [a, b], 0, frozenset(), {"work": 9.0, "gideon": 1.0})
    assert got == [(r1, b)]


def test_starvation_that_ends_by_going_quiet_is_logged_as_quiet():
    """Name the Break: starvation end recorded only on "one finished" -> for a period whose demand simply went away, the log has a start but no end."""
    events = []
    sc, off = _incident_sched(events)
    g = sc.acquire("gideon", I, preemptible=False)                     # interactive holds the slot: nobody can preempt
    for _ in range(7):
        sc.acquire("work", BT, preemptible=True)
        off[0] += 50.0
    assert sc.snapshot()["starved"] == ["work/batch"]
    off[0] += 400.0
    assert sc.snapshot()["starved"] == []
    ends = [e for e in events if e["event"] == "starve_end"]
    assert [(e["caller"], e["priority"], e["why"]) for e in ends] == [("work", BT, "quiet")]
    assert sum(1 for e in events if e["event"] == "starve_start") == 1
    sc.release(g)


def test_a_broken_event_sink_never_breaks_scheduling(monkeypatch):
    """Review round 2 #8: the callback raises, and warning to stderr raises too -> the exception escapes mid-admission, the ticket is in running but nobody releases it, the slot is lost.
    Name the Break: the warning in `_emit` not guarded -> acquire raises -> red."""
    class BrokenStderr:
        def write(self, _s):
            raise OSError("broken pipe")

        def flush(self):
            raise OSError("broken pipe")

    def boom(_ev):
        raise RuntimeError("disk full")
    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    sc = _sched3(on_event=boom)
    t = sc.acquire("work", B, preemptible=True)
    assert t.outcome == S.ADMITTED
    sc.release(t, done=True)
    assert sc.snapshot()["running"] == []


def test_snapshot_reports_stream_and_idle_since_the_last_byte():
    """Facts the health check uses to judge "stuck": streaming / time since last byte. Name the Break: not reported / idle counted from admission and not reset by output."""
    clock = [100.0]
    sc = _sched3(clock=lambda: clock[0])
    t = sc.acquire("work", B, preemptible=True)
    clock[0] = 400.0
    row = sc.snapshot()["running"][0]
    assert (row["stream"], row["age_s"], row["idle_s"]) == (True, 300.0, 300.0)
    sc.note_progress(t)
    clock[0] = 405.0
    row = sc.snapshot()["running"][0]
    assert (row["age_s"], row["idle_s"]) == (305.0, 5.0)
    sc.release(t)
    n = sc.acquire("gideon", I, preemptible=False)
    assert sc.snapshot()["running"][0]["stream"] is False
    sc.release(n)


def test_a_scheduler_refuses_a_priority_it_was_not_built_for():
    """The embedding scheduler accepts only two priorities: giving it batch is a programming error, reported before enqueueing (⛔ not a KeyError after admission holding the slot)."""
    sc = _sched(caps={"work": 1})
    with pytest.raises(ValueError):
        sc.acquire("work", BT, preemptible=True)
    with pytest.raises(ValueError):
        S.Scheduler(caps={"work": 1}, priorities=("interactive", "urgent"))


#: Fallback cap on how long `HOLD` requests wait to be released (a test that forgets to release can't hog the fake engine forever).
HOLD_MAX_S = 20.0


class SerialEngine:
    """One request at a time (a lock); streaming writes chunk by chunk slowly, and if a write fails (connection cut) it records cancelled and releases the lock; non-streaming sleeps then answers.
    `content` is the request's tag (content of the first message), `max_tokens` = number of chunks.
    Tags starting with `HOLD`: hold the engine until the test calls `release.set()` (streaming emits two chunks, then one per `gap` until released; non-streaming answers after release).
    "Do X while it is still running, then let it go" always uses HOLD -- ⛔ never fit an "N chunks × gap" total inside the scheduler's queue limit:
    under timer coalescing each sleep's error accumulates N times, while the queue limit errs only once (pitfall card
    docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md)。
    `slack` = extra seconds per sleep (the fixture's `coalesced` variant uses `TIMER_SLACK_S` to simulate timer coalescing in friday's dispatched sessions)."""

    def __init__(self, gap=0.05, slack=0.0):
        self.gap = gap
        self.slack = slack
        self.sleep = time.sleep                                 # test_coalesced_variant_… swaps it for a recorder
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.events = []
        outer = self

        class Hd(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                tag = body["messages"][0]["content"]
                blocks = int(body.get("max_tokens") or 2)
                with outer.lock:
                    outer.events.append(("start", tag, time.monotonic(), self.headers.get(C.PRIORITY_HEADER)))
                    if not body.get("stream"):
                        if tag.startswith("HOLD"):
                            outer.release.wait(HOLD_MAX_S)
                        else:
                            outer.nap(outer.gap * blocks)
                        raw = json.dumps({"choices": [{"message": {"content": tag}}],
                                          "usage": {"prompt_tokens": 3, "completion_tokens": blocks}}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        outer.events.append(("done", tag, time.monotonic(), None))
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        if tag.startswith("CUT"):                  # write two chunks then close without [DONE] (engine restart / crash)
                            for i in range(2):
                                self.wfile.write(b'data: {"choices":[{"delta":{"content":"%d "}}]}\n\n' % i)
                                self.wfile.flush()
                            outer.events.append(("cut", tag, time.monotonic(), None))
                            self.close_connection = True
                            return
                        if tag.startswith("BIG"):                  # write many large chunks at once (tests "client not reading")
                            big = b'data: {"choices":[{"delta":{"content":"' + b"x" * 65000 + b'"}}]}\n\n'
                            for _ in range(blocks):
                                self.wfile.write(big)
                            self.wfile.flush()
                            outer.events.append(("done", tag, time.monotonic(), None))
                            self.close_connection = True
                            return
                        hold, t_hold, i = tag.startswith("HOLD"), time.monotonic(), 0
                        while not outer.stream_done(hold, i, blocks, t_hold):
                            self.wfile.write(b'data: {"choices":[{"delta":{"content":"%d "}}]}\n\n' % i)
                            self.wfile.flush()
                            if i == 1:
                                outer.events.append(("streaming", tag, time.monotonic(), None))
                            outer.nap(outer.gap)
                            i += 1
                        self.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                                         b'"usage":{"prompt_tokens":3,"completion_tokens":%d}}\n\n'
                                         b"data: [DONE]\n\n" % i)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        outer.events.append(("cancelled", tag, time.monotonic(), None))
                        self.close_connection = True
                        return
                    outer.events.append(("done", tag, time.monotonic(), None))
                    self.close_connection = True

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def nap(self, seconds):
        self.sleep(seconds + self.slack)

    def stream_done(self, hold, i, blocks, t_hold):
        """Has the stream finished writing (`i` = chunks written). HOLD: at least two chunks ("emitting"), then until the test releases it; others: all `blocks` chunks."""
        if hold:
            return i >= 2 and (self.release.is_set() or time.monotonic() - t_hold > HOLD_MAX_S)
        return i >= blocks

    def close(self):
        self.release.set()                                # even if a case fails midway, don't leave HOLD requests occupying threads until the fallback
        self.srv.shutdown()
        self.srv.server_close()

    def first(self, kind, tag):
        return next((e for e in self.events if e[0] == kind and e[1] == tag), None)


def _fair_settings(tmp_path, eng, sc):
    return PX.Settings(deploy=make_deploy(tmp_path), engine=eng.srv.server_address, engine_key=KE,
                       keyring=PX.KeyRing.static({"work": KW, "gideon": KG}), usage_root=str(tmp_path / "u"),
                       pin_model="/h/m", sched=sc)


#: Every end-to-end case through the proxy runs twice: `exact` (fake engine sleeps by gap) / `coalesced` (each sleep oversleeps by `TIMER_SLACK_S`).
#: The latter reproduces friday's dispatched-session timer coalescing on any machine => cases that "fit N chunks × gap inside the queue limit" go red in an ordinary terminal,
#: instead of being discovered only when they block a push in a dispatched session's pre-push.
_TIMER_PARAMS = dict(params=[0.0, TIMER_SLACK_S], ids=["exact", "coalesced"])


def _timed_engine(request):
    """`fair` / `fair3` share this single place that hands the variant parameters to the fake engine (locked by test_coalesced_variant_oversleeps_every_fake_engine_block)."""
    return SerialEngine(slack=request.param)


@pytest.fixture(**_TIMER_PARAMS)
def fair(tmp_path, request):
    eng = _timed_engine(request)
    sc = S.Scheduler(slots=1, caps={"work": 2, "gideon": 2, PROBE: 2}, max_wait_s={I: 3.0, B: 3.0},
                     retry_after_s={I: 5, B: 20}, est_hold_s={I: 1.0, B: 1.0}, jitter=0.0, priorities=(I, B))
    settings = _fair_settings(tmp_path, eng, sc)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield {"engine": eng, "proxy": srv.server_address, "root": str(tmp_path / "u"), "sched": sc}
    srv.shutdown()
    srv.server_close()
    eng.close()


def _post(addr, key, body, headers=None, timeout=20, path="/v1/chat/completions"):
    conn = http.client.HTTPConnection(*addr, timeout=timeout)
    h = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    h.update(headers or {})
    conn.request("POST", path, body=json.dumps(body).encode(), headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, dict(r.getheaders()), raw


def _logs(root, caller, want, wait_s=5.0):
    deadline = time.monotonic() + wait_s
    while True:
        p = os.path.join(root, "usage", caller)
        rows = []
        for f in (os.listdir(p) if os.path.isdir(p) else []):
            with open(os.path.join(p, f), encoding="utf-8") as fh:
                rows += [json.loads(x) for x in fh if x.strip()]
        if len(rows) >= want or time.monotonic() > deadline:
            return rows
        time.sleep(0.02)


def _sse_errors(raw: bytes):
    out = []
    for ev in raw.replace(b"\r\n", b"\n").split(b"\n\n"):
        for ln in ev.split(b"\n"):
            if ln.startswith(b"data:") and b'"error"' in ln:
                out.append(json.loads(ln[5:].strip())["error"])
    return out


def test_coalesced_variant_oversleeps_every_fake_engine_block(fair, request):
    """The teeth of the `coalesced` variant: the fake engine oversleeps by `TIMER_SLACK_S` on **every** sleep (errors accumulate per call, like real timer coalescing), `exact` doesn't;
    the fixture really runs both variants. sleep is swapped for a recorder, expected values hand-written (default gap 0.05: streaming 4 chunks each gap + slack, non-streaming once 3 × gap + slack)
    -- ⛔ no wall clock (this session's own timer coalescing could swallow the difference between variants). Name the Break: slack added only once / some path not using `nap` /
    the fixture not passing parameters to the fake engine / coalesced variant deleted / `TIMER_SLACK_S` set below the measured (up to ~150ms) -> both variants identical,
    and accumulating-error cases go red only in dispatched sessions again -> red."""
    assert _TIMER_PARAMS["ids"] == ["exact", "coalesced"] and _TIMER_PARAMS["params"][0] == 0.0 and TIMER_SLACK_S >= 0.15
    slack = {"exact": 0.0, "coalesced": TIMER_SLACK_S}[request.node.callspec.id]
    eng = fair["engine"]
    slept = []
    eng.sleep = slept.append
    for body in ({"stream": True, "max_tokens": 4}, {"max_tokens": 3}):
        conn = http.client.HTTPConnection(*eng.srv.server_address, timeout=10)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(
            {**body, "messages": [{"role": "user", "content": "T"}]}).encode(), headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        assert r.status == 200 and raw, raw
    assert slept == pytest.approx([0.05 + slack] * 4 + [3 * 0.05 + slack]), slept


def test_gideon_short_request_cuts_in_front_of_a_long_work_stream(fair):
    """Name the Break: the proxy doesn't queue / preempt -> Gideon queues the full 3s and gets 503, scheduler-measured queue time ≥ 3000ms (assert < 500 goes red);
    preempting without dropping the engine connection -> W runs to the end (`done` present, `cancelled` absent) -> red;
    preempting without sending the preempted client an error event with retry_after + reason -> the work-side client only sees the stream break.
    ⛔ "Barely waits" is not judged by wall clock: it includes the fake engine's per-chunk sleeps (pitfall card docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md)."""
    got = {}

    def work():
        got["w"] = _post(fair["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 120,
                                             "messages": [{"role": "user", "content": "W"}]},
                         headers={C.PRIORITY_HEADER: "background"})          # header given explicitly: later asserted not to be passed to the engine
    th = threading.Thread(target=work, daemon=True)
    th.start()
    _until(lambda: fair["engine"].first("streaming", "W") is not None, what="the work-side request is really emitting")
    st, _h, raw = _post(fair["proxy"], KG, {"model": "q", "max_tokens": 2,
                                            "messages": [{"role": "user", "content": "G"}]})
    assert st == 200 and json.loads(raw)["choices"][0]["message"]["content"] == "G"   # without preemption: 503 after queueing 3s
    th.join(10)
    wst, _wh, wraw = got["w"]
    assert wst == 200 and b"[DONE]" not in wraw
    last = [ln for ln in wraw.split(b"\n") if ln.startswith(b"data: ")][-1]
    err = json.loads(last[6:])["error"]
    assert err["code"] == 503 and err["retry_after"] == 10 and err["reason"] == "preempted"
    eng = fair["engine"]
    assert eng.first("cancelled", "W") is not None and eng.first("done", "W") is None
    assert eng.first("start", "G")[2] >= eng.first("cancelled", "W")[2]     # serial: W stops before G runs
    assert eng.first("start", "W")[3] is None                             # the priority header is for the proxy only, not forwarded to the engine
    w = _logs(fair["root"], "work", 1)[0]
    g = _logs(fair["root"], "gideon", 1)[0]
    assert (w["priority"], w["queue"]) == (B, S.PREEMPTED)
    assert (g["priority"], g["queue"], g["status"]) == (I, S.ADMITTED, 200)
    assert isinstance(g["queue_wait_ms"], int) and g["queue_wait_ms"] < 500


def _fill_work_cap(fair, tags):
    """work fills its quota (2): the first HOLDs the engine (running until released), the second queues behind it; wait for each to register by scheduler state.
    ⛔ Don't let the first run "N chunks × gap": it must run until the third gets 429 (too short -> the third doesn't hit the quota), yet finish within the second's queue limit
    (too long -> the second times out) -- a timing race on both ends, one end always loses under timer coalescing (pitfall card
    docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md)。"""
    ths, got = [], {}
    for i, (tag, blocks) in enumerate(tags):
        def go(tag=tag, blocks=blocks):
            got[tag] = _post(fair["proxy"], KW, {"model": "q", "stream": True, "max_tokens": blocks,
                                                 "messages": [{"role": "user", "content": tag}]})
        th = threading.Thread(target=go, daemon=True)
        th.start()
        ths.append(th)
        _until(lambda i=i: len(fair["sched"].snapshot()["running"]) + _n_waiting(fair["sched"], "work") == i + 1,
               what="%s registered" % tag)
    return ths, got


def test_over_cap_is_429_with_retry_after_reason_and_logged(fair):
    """Name the Break: 429 body without `reason=queue_full` -> clients can't tell "my own quota is full" from "queue timeout" -> red;
    over-quota queued instead of rejected on the spot -> the third queues 3s and gets 503 -> red; usage log missing the outcome -> red."""
    ths, got = _fill_work_cap(fair, [("HOLD-W0", 20), ("W1", 2)])
    st, h, raw = _post(fair["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 2,
                                           "messages": [{"role": "user", "content": "W-extra"}]})
    fair["engine"].release.set()                                  # got the 429: let W0 go, W1 enters the engine next
    err = json.loads(raw)["error"]
    assert st == 429 and h.get("Retry-After") == "20"
    assert (err["retry_after"], err["reason"], err["type"]) == (20, "queue_full", "rate_limit_error")
    assert err["message"].startswith("rate limit exceeded (HTTP 429, retry after 20s): ")
    assert fair["engine"].first("start", "W-extra") is None
    for th in ths:
        th.join(10)
    assert [got[t][0] for t in ("HOLD-W0", "W1")] == [200, 200] and all(b"[DONE]" in got[t][2] for t in got)
    rows = _logs(fair["root"], "work", 3)
    assert sorted(r["queue"] for r in rows) == sorted([S.ADMITTED, S.ADMITTED, S.FULL])


def test_over_cap_on_the_anthropic_route_uses_the_anthropic_shell(fair):
    ths, _got = _fill_work_cap(fair, [("HOLD-A0", 20), ("A1", 2)])
    st, _h, raw = _post(fair["proxy"], KW, {"model": "q", "messages": [{"role": "user", "content": "A-extra"}]},
                        path="/v1/messages")
    fair["engine"].release.set()
    j = json.loads(raw)
    assert st == 429 and j["type"] == "error" and j["error"]["reason"] == "queue_full"
    for th in ths:
        th.join(10)


def test_unknown_priority_header_is_400_and_never_reaches_the_engine(fair):
    st, _h, raw = _post(fair["proxy"], KG, {"model": "q", "messages": [{"role": "user", "content": "x"}]},
                        headers={C.PRIORITY_HEADER: "urgent"})
    assert st == 400 and "urgent" in raw.decode("utf-8")
    assert fair["engine"].events == []


def test_background_that_is_preempted_before_connecting_never_reaches_the_engine(fair, monkeypatch):
    """Background pauses `BACKGROUND_SETTLE_S` after getting the slot before connecting to the engine; an interactive arrival during that window -> background gets 503 directly (reason=preempted),
    and the engine never sees it. Name the Break: removing the pause -> background connects first -> the fake engine receives it -> red; 503 without reason -> red."""
    monkeypatch.setattr(C, "BACKGROUND_SETTLE_S", 3.0)             # widen the window: under load G may arrive late and still be in it
    got = {}

    def work():
        got["w"] = _post(fair["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 40,
                                             "messages": [{"role": "user", "content": "W-early"}]})
    th = threading.Thread(target=work, daemon=True)
    th.start()
    _until(lambda: bool(fair["sched"].snapshot()["running"]), timeout=2, what="W-early got the slot")
    st, _h, _raw = _post(fair["proxy"], KG, {"model": "q", "max_tokens": 2,
                                             "messages": [{"role": "user", "content": "G-early"}]})
    th.join(10)
    assert st == 200
    wst, wh, wraw = got["w"]
    assert wst == 503 and wh.get("Retry-After") == "10"
    err = json.loads(wraw)["error"]
    assert (err["retry_after"], err["reason"]) == (10, "preempted")
    assert fair["engine"].first("start", "W-early") is None
    assert _logs(fair["root"], "work", 1)[0]["queue"] == S.PREEMPTED


def test_a_client_that_stops_reading_does_not_hold_the_only_slot(fair, monkeypatch):
    """Gideon's process hangs with the connection open and stops reading: it holds the only slot (interactive, nobody can preempt).
    Name the Break: proxy writes to the client without a timeout -> the slot is held forever, everyone after queues to the limit and gets 503 (assert 200 goes red)."""
    monkeypatch.setattr(C, "CLIENT_STALL_S", 0.5)
    stuck = socket.socket()
    stuck.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    stuck.connect(fair["proxy"])
    body = json.dumps({"model": "q", "stream": True, "max_tokens": 300,
                       "messages": [{"role": "user", "content": "BIG-stuck"}]}).encode()
    stuck.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + KG.encode()
                  + b"\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    try:
        _until(lambda: fair["engine"].first("start", "BIG-stuck") is not None, timeout=3, what="BIG-stuck entered the engine")
        st, _h, raw = _post(fair["proxy"], KW, {"model": "q", "max_tokens": 2,
                                                "messages": [{"role": "user", "content": "W-after"}]},
                            headers={C.PRIORITY_HEADER: "interactive"})
        assert st == 200 and json.loads(raw)["choices"][0]["message"]["content"] == "W-after"
    finally:
        stuck.close()
    g = _logs(fair["root"], "gideon", 1)[0]
    assert g["client_disconnected"] is True


def test_a_non_stream_background_request_is_not_cut_by_the_proxy(fair):
    """Proxy wiring: a non-streaming background request's ticket must be "non-preemptible" (the engine ignores disconnects for non-streaming and generates it all anyway).
    Name the Break: the proxy always passes preemptible=True -> this non-streaming request is preempted and the client gets 503.
    W-json HOLDs the engine and is released only once G-wait is really queued (⛔ no race like "W-json sleeps 1.5s and surely finishes within G-wait's 3s queue limit")."""
    got = {}

    def post(key, name, tag):
        got[name] = _post(fair["proxy"], key, {"model": "q", "max_tokens": 2,
                                               "messages": [{"role": "user", "content": tag}]})
    th = threading.Thread(target=post, args=(KW, "w", "HOLD-W-json"), daemon=True)
    th.start()
    _until(lambda: fair["engine"].first("start", "HOLD-W-json") is not None, what="W-json entered the engine")
    th_g = threading.Thread(target=post, args=(KG, "g", "G-wait"), daemon=True)
    th_g.start()
    _until(lambda: _n_waiting(fair["sched"], "gideon") == 1 or "w" in got, what="G-wait queued behind W-json (or W-json preempted)")
    fair["engine"].release.set()
    th.join(10)
    th_g.join(10)
    assert got["w"][0] == 200 and json.loads(got["w"][2])["choices"][0]["message"]["content"] == "HOLD-W-json"
    assert got["g"][0] == 200
    assert fair["engine"].first("start", "G-wait")[2] >= fair["engine"].first("done", "HOLD-W-json")[2]


def test_a_queued_request_whose_client_left_is_dropped_before_the_engine(fair):
    """Proxy wiring: client disconnects while queued -> dequeued, recorded as `gone` (499), ⛔ not admitted to the engine for nothing once its turn comes.
    Name the Break: the proxy doesn't pass `_client_gone` to the scheduler -> it queues to the limit and is recorded as timeout.
    G-hold HOLDs the only slot and is released only after W-gone's usage line is on disk (⛔ no race like "G-hold sleeps 1.5s, slower than dequeue detection")."""
    got = {}

    def hold():
        got["g"] = _post(fair["proxy"], KG, {"model": "q", "max_tokens": 30,
                                             "messages": [{"role": "user", "content": "HOLD-G"}]})
    th = threading.Thread(target=hold, daemon=True)
    th.start()
    _until(lambda: fair["engine"].first("start", "HOLD-G") is not None, what="G-hold entered the engine")
    s2 = socket.socket()
    s2.connect(fair["proxy"])
    body = json.dumps({"model": "q", "stream": True, "max_tokens": 2,
                       "messages": [{"role": "user", "content": "W-gone"}]}).encode()
    s2.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + KW.encode()
               + b"\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    _until(lambda: _n_waiting(fair["sched"], "work") == 1, what="W-gone queued")
    s2.close()                                                    # the queued client leaves
    w = _logs(fair["root"], "work", 1)[0]                         # bounded wait (5s > queue limit 3s): even if broken it waits for that timeout line
    fair["engine"].release.set()
    th.join(10)
    assert w["queue"] == S.GONE and w["status"] == 499, w
    assert fair["engine"].first("start", "W-gone") is None and got["g"][0] == 200


def test_a_background_stream_that_ran_to_the_end_clears_the_hunger_clock(fair):
    """Proxy wiring: a background request finishing normally -> `release(done=True)` -> this background demand period resets.
    Name the Break: the proxy always passes done=False -> the timer never resets, after 5 minutes every work-side background request becomes non-preemptible."""
    st, _h, raw = _post(fair["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 3,
                                            "messages": [{"role": "user", "content": "W-done"}]})
    assert st == 200 and b"[DONE]" in raw
    _until(lambda: fair["sched"].snapshot()["bg_waiting_s"] == {}, timeout=3, what="starvation timer reset")


def test_engine_that_drops_the_stream_gets_the_client_a_retryable_error_event(fair):
    """Name the Break: the proxy passes the engine's EOF straight to the client -> the client only sees "the stream ended before [DONE]" -> no error event -> red;
    event without reason=engine_cut -> red."""
    st, _h, raw = _post(fair["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 4,
                                            "messages": [{"role": "user", "content": "CUT-1"}]})
    assert st == 200 and b"[DONE]" not in raw
    errs = _sse_errors(raw)
    assert len(errs) == 1, raw[-300:]
    assert (errs[0]["code"], errs[0]["retry_after"], errs[0]["reason"]) == (503, 30, "engine_cut")
    w = _logs(fair["root"], "work", 1)[0]
    assert w["error"] == PX.ENGINE_CUT_WHY and w["client_disconnected"] is False


def test_queue_budget_header_shortens_the_wait_and_garbage_is_400(fair):
    """The slot is held by an interactive request (non-preemptible); the work side says "queue at most 0 seconds" -> 503 on the spot (reason=queue_timeout, the configured limit is 3s);
    an unrecognized value -> 400, never reaches the engine. Name the Break: the proxy ignores the header / lets it extend the limit / silently defaults unrecognized values -> red."""
    got = {}

    def hold():
        got["g"] = _post(fair["proxy"], KG, {"model": "q", "max_tokens": 30,       # HOLD: non-streaming, holds until released
                                             "messages": [{"role": "user", "content": "HOLD-G"}]})
    th = threading.Thread(target=hold, daemon=True)
    th.start()
    _until(lambda: fair["engine"].first("start", "HOLD-G") is not None, what="G-hold entered the engine")
    st, hdr, raw = _post(fair["proxy"], KW, {"model": "q", "max_tokens": 2,
                                             "messages": [{"role": "user", "content": "W-0"}]},
                         headers={C.PRIORITY_HEADER: I, C.QUEUE_BUDGET_HEADER: "0"})
    assert st == 503 and hdr.get("Retry-After")
    err = json.loads(raw)["error"]
    assert err["reason"] == "queue_timeout" and err["retry_after"] == int(hdr["Retry-After"])
    w0 = _logs(fair["root"], "work", 1)[0]                          # queue time measured by the scheduler itself (unaffected by HTTP round trips / load)
    assert w0["queue"] == S.TIMEOUT and w0["queue_wait_ms"] < 1500, w0   # without the header it would queue the full 3000ms
    st2, _h2, _r2 = _post(fair["proxy"], KW, {"model": "q", "max_tokens": 2,
                                              "messages": [{"role": "user", "content": "W-bad"}]},
                          headers={C.QUEUE_BUDGET_HEADER: "soon"})
    fair["engine"].release.set()
    assert st2 == 400
    th.join(10)
    assert got["g"][0] == 200
    assert fair["engine"].first("start", "W-0") is None and fair["engine"].first("start", "W-bad") is None


def test_drain_cuts_in_flight_streams_with_a_restart_notice_and_closes_the_queue(tmp_path):
    """Shutdown (`drain` after SIGINT): the running long stream is cut + gets a 503 error event (retry_after = 3, reason=restarting),
    queued ones get 503 on the spot (with reason too), the listener is closed. Name the Break: no notice / queued ones wait out the limit / waiting for the long stream to finish -> red."""
    eng = SerialEngine(gap=0.05)
    sc = S.Scheduler(slots=1, caps={"work": 3, "gideon": 2, PROBE: 2}, max_wait_s={I: 30.0, B: 30.0},
                     retry_after_s={I: 5, B: 20}, priorities=(I, B))
    settings = _fair_settings(tmp_path, eng, sc)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    addr = srv.server_address
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    got = {}

    def go(key, tag, n):
        got[tag] = _post(addr, key, {"model": "q", "stream": True, "max_tokens": n,
                                     "messages": [{"role": "user", "content": tag}]}, timeout=30)
    t_long = threading.Thread(target=go, args=(KW, "W-long", 400), daemon=True)   # 400 chunks × 0.05s = 20s
    t_long.start()
    _until(lambda: eng.first("start", "W-long") is not None, what="W-long entered the engine")
    t_q = threading.Thread(target=go, args=(KW, "W-queued", 2), daemon=True)
    t_q.start()
    _until(lambda: bool(sc.snapshot()["waiting"]), what="W-queued queued")
    assert sc.snapshot()["waiting"] == {"work": {B: 1}}
    srv.shutdown()                                            # in production a KeyboardInterrupt interrupts serve_forever
    t0 = time.monotonic()
    res = PX.drain(settings, srv, drain_s=0.3, cut_grace_s=3.0)
    took = time.monotonic() - t0
    t_long.join(10)
    t_q.join(10)
    eng.close()
    assert took < 10.0, took                                  # didn't wait out the 20s long stream (wind-down by construction ≤ 0.3 + 3s; margin for load)
    assert res["queued_closed"] == 1 and res["in_flight"] == 1 and res["cut"] == 1 and res["left"] == 0, res
    st, _hdr, raw = got["W-long"]
    errs = _sse_errors(raw)
    assert st == 200 and len(errs) == 1, raw[-300:]
    assert (errs[0]["code"], errs[0]["retry_after"], errs[0]["reason"]) == (503, 3, "restarting")
    st2, hdr2, raw2 = got["W-queued"]
    assert st2 == 503 and hdr2.get("Retry-After") == "3" and eng.first("start", "W-queued") is None
    assert json.loads(raw2)["error"]["reason"] == "restarting"
    with pytest.raises(OSError):                              # listener closed
        socket.create_connection(addr, timeout=1).close()
    rows = _logs(str(tmp_path / "u"), "work", 2)
    assert sorted(r["queue"] for r in rows) == sorted([S.ADMITTED, S.CLOSED])


@pytest.fixture(**_TIMER_PARAMS)
def fair3(tmp_path, request):
    eng = _timed_engine(request)
    sc = S.Scheduler(slots=1, caps={"work": 3, "gideon": 2, PROBE: 2}, max_wait_s={I: 3.0, B: 3.0, BT: 3.0},
                     retry_after_s={I: 5, B: 20, BT: 20}, est_hold_s={I: 1.0, B: 1.0, BT: 1.0}, jitter=0.0)
    settings = _fair_settings(tmp_path, eng, sc)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield {"engine": eng, "proxy": srv.server_address, "root": str(tmp_path / "u"), "sched": sc}
    srv.shutdown()
    srv.server_close()
    eng.close()


def test_agent_turn_cuts_in_front_of_a_long_batch_stream_through_the_proxy(fair3):
    """End to end: a 6s batch stream is running and the same caller's agent request (background) grabs the slot on the spot; the batch one gets an error event with
    retry_after + reason=preempted. Name the Break: proxy / scheduler don't let background preempt batch -> the agent queues the full 3s and gets 503
    (scheduler-measured queue time ≥ 3000ms) -> red; slow to connect to the engine after admission (settle stretched to seconds) -> gap between "BT cut -> AG start" engine events ≥ 1s -> red.
    "On the spot" is judged by the scheduler's `queue_wait_ms` and engine event gaps, ⛔ not wall clock: the wall clock includes the fake engine's per-chunk sleeps, which stretch together under timer coalescing
    (pitfall card docs/pitfalls/devtools/fake-engine-busy-time-is-an-event-not-a-sleep-sum.md)."""
    got = {}

    def batch():
        got["b"] = _post(fair3["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 120,
                                              "messages": [{"role": "user", "content": "BT"}]},
                         headers={C.PRIORITY_HEADER: BT})
    th = threading.Thread(target=batch, daemon=True)
    th.start()
    _until(lambda: fair3["engine"].first("streaming", "BT") is not None, what="the batch one is really emitting")
    st, _h, raw = _post(fair3["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 4,
                                             "messages": [{"role": "user", "content": "AG"}]},
                        headers={C.PRIORITY_HEADER: B})
    assert st == 200 and b"[DONE]" in raw, raw[-300:]
    th.join(10)
    bst, _bh, braw = got["b"]
    assert bst == 200 and b"[DONE]" not in braw
    err = _sse_errors(braw)[-1]
    assert (err["code"], err["retry_after"], err["reason"]) == (503, C.PREEMPTED_RETRY_AFTER_S, "preempted")
    eng = fair3["engine"]
    assert eng.first("cancelled", "BT") is not None and eng.first("start", "AG")[2] >= eng.first("cancelled", "BT")[2]
    assert eng.first("start", "AG")[2] - eng.first("cancelled", "BT")[2] < 1.0      # after admission only the settle pause before connecting
    rows = {r["queue"]: r for r in _logs(fair3["root"], "work", 2)}
    assert rows[S.PREEMPTED]["priority"] == BT and rows[S.ADMITTED]["priority"] == B
    assert rows[S.ADMITTED]["queue_wait_ms"] < 500, rows                  # got it on the spot; without preemption it would queue the full 3000ms


def test_batch_that_is_preempted_before_connecting_never_reaches_the_engine(fair3, monkeypatch):
    """Batch also pauses `BACKGROUND_SETTLE_S` after getting the slot; a background arrival in that window -> batch gets 503 directly, the engine never sees it.
    Name the Break: the pause applies only to background (batch, preempted right after admission, gets merged into the same prefill batch as its preemptor)."""
    monkeypatch.setattr(C, "BACKGROUND_SETTLE_S", 3.0)
    got = {}

    def batch():
        got["b"] = _post(fair3["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 40,
                                              "messages": [{"role": "user", "content": "BT-early"}]},
                         headers={C.PRIORITY_HEADER: BT})
    th = threading.Thread(target=batch, daemon=True)
    th.start()
    _until(lambda: bool(fair3["sched"].snapshot()["running"]), timeout=2, what="BT-early got the slot")
    st, _h, _raw = _post(fair3["proxy"], KG, {"model": "q", "stream": True, "max_tokens": 2,
                                              "messages": [{"role": "user", "content": "AG-early"}]},
                         headers={C.PRIORITY_HEADER: B})
    th.join(10)
    assert st == 200
    bst, bh, braw = got["b"]
    assert bst == 503 and json.loads(braw)["error"]["reason"] == "preempted"
    assert fair3["engine"].first("start", "BT-early") is None


def test_proxy_notes_progress_while_a_stream_flows(fair3):
    """The proxy records progress for every chunk forwarded (the health check uses it to judge stuck). Name the Break: proxy doesn't call note_progress ->
    a long-emitting stream's idle_s keeps growing and equals age_s (long agent requests reported as stuck) -> red.
    P HOLDs and keeps emitting until released; wait by scheduler snapshot until it has held 1.5s (⛔ no fixed sleep + "idle < 0.6": under timer coalescing one chunk interval
    can itself approach that line); idle may only be one chunk interval, far below half of age."""
    fair3["engine"].gap = 0.1
    th = threading.Thread(target=_post, args=(fair3["proxy"], KW, {"model": "q", "stream": True, "max_tokens": 30,
                                                                   "messages": [{"role": "user", "content": "HOLD-P"}]}),
                          kwargs={"headers": {C.PRIORITY_HEADER: B}}, daemon=True)
    th.start()
    _until(lambda: fair3["engine"].first("streaming", "HOLD-P") is not None, what="P is emitting")
    seen = []

    def aged():
        seen[:] = fair3["sched"].snapshot()["running"]
        return bool(seen) and seen[0]["age_s"] >= 1.5
    _until(aged, what="P has held the slot 1.5s")
    fair3["engine"].release.set()
    row = seen[0]
    assert row["stream"] is True and row["idle_s"] < row["age_s"] / 2, row
    th.join(10)


def test_starved_batch_cuts_a_long_background_stream_through_the_proxy_and_the_log_tells_the_story(tmp_path, capsys):
    """End to end (the friday 2026-12-02 bug): a long gideon background stream keeps holding the only slot; work's batch starves enough while queued -> preempts that long stream on the spot
    and finishes; the gideon one gets an error event with reason=preempted; scheduler events land in `<usage_root>/sched/<day>.jsonl`, readable and reconstructable in order.
    Threshold squeezed to 1s (queue limit 8s), ⛔ not a wall-clock race: "starved enough" just has to happen within the queue limit. Name the Break: starving pairs don't preempt / no re-rank when starving while queued ->
    batch queues the full 8s and gets 503; proxy doesn't wire scheduler events -> this period is missing from the log."""
    eng = SerialEngine(gap=0.05)
    sc = S.Scheduler(slots=1, caps={"work": 3, "gideon": 2, PROBE: 2}, max_wait_s={I: 3.0, B: 3.0, BT: 8.0},
                     retry_after_s={I: 5, B: 20, BT: 20}, est_hold_s={I: 1.0, B: 1.0, BT: 1.0}, jitter=0.0,
                     starvation_s=1.0, demand_gap_s=30.0)
    settings = _fair_settings(tmp_path, eng, sc)
    srv = PX.serve(settings, ("127.0.0.1", 0))
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    got = {}
    try:
        def gideon():
            got["g"] = _post(srv.server_address, KG, {"model": "q", "stream": True, "max_tokens": 2,
                                                      "messages": [{"role": "user", "content": "HOLD-G-long"}]},
                             headers={C.PRIORITY_HEADER: B}, timeout=30)
        th = threading.Thread(target=gideon, daemon=True)
        th.start()
        _until(lambda: eng.first("streaming", "HOLD-G-long") is not None, what="gideon's long stream is emitting")
        st, _h, raw = _post(srv.server_address, KW, {"model": "q", "stream": True, "max_tokens": 3,
                                                     "messages": [{"role": "user", "content": "BT-starved"}]},
                            headers={C.PRIORITY_HEADER: BT}, timeout=30)
        assert st == 200 and b"[DONE]" in raw, raw[-300:]
        th.join(10)
        gst, _gh, graw = got["g"]
        err = _sse_errors(graw)[-1]
        assert gst == 200 and (err["reason"], err["retry_after"]) == ("preempted", C.PREEMPTED_RETRY_AFTER_S)
        assert "starving" in err["message"] and "work/batch" in err["message"]
        assert eng.first("cancelled", "HOLD-G-long")[2] <= eng.first("start", "BT-starved")[2]
        rows = {r["priority"]: r for r in _logs(str(tmp_path / "u"), "work", 1)}
        assert rows[BT]["queue"] == S.ADMITTED and rows[BT]["queue_wait_ms"] < 8000
        assert settings.sched_log.flush(5.0)
        evs = U.read_sched(str(tmp_path / "u"), since=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5))
        story = [(e["event"], e.get("caller"), e.get("priority")) for e in evs]
        want = [("admit", "gideon", B), ("starve_start", "work", BT), ("preempt", "gideon", B), ("admit", "work", BT),
                ("starve_end", "work", BT), ("release", "work", BT)]
        assert [x for x in story if x in want] == want, story
        pre = next(e for e in evs if e["event"] == "preempt")
        assert (pre["by_caller"], pre["by_priority"], pre["by_hunger"]) == ("work", BT, True)
        assert next(e for e in evs if e["event"] == "admit" and e["caller"] == "work")["protected"] is True
        assert all(set(e) <= {"ts", "event", "caller", "priority", "seq", "queue_wait_s", "stream", "protected",
                              "shielded", "held_s", "done", "by_caller", "by_priority", "by_seq", "by_hunger", "why",
                              "waited_s", "retry_after_s"} for e in evs), "scheduler events carry only caller / priority / seconds, ⛔ no content"
        err_out = capsys.readouterr().err
        assert "starving  " in err_out and "because it was starving" in err_out, err_out
    finally:
        srv.shutdown()
        srv.server_close()
        eng.close()
