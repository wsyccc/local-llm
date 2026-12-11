# -*- coding: utf-8 -*-
"""Per-caller usage logs (`serve/usage.py`): usage extraction (unavailable = None, not 0), daily retention, summaries, percentiles. Expected values are hand-written."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from local_llm.serve import usage as U  # noqa: E402


# ═══════════ usage extraction ═══════════
def test_extract_openai_stream_takes_the_last_usage_chunk_and_dspark_extras():
    tail = (b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":2,'
            b'"prompt_tokens_details":{"cached_tokens":5}},"x_mlx_dspark":{"accept_len":2.5,"decode_tokens_per_sec":17.0}}\n\n'
            b"data: [DONE]\n\n")
    got = U.extract("text/event-stream", b"", tail)
    assert (got["prompt_tokens"], got["completion_tokens"], got["cached_tokens"], got["accept_len"],
            got["engine_decode_tps"]) == (11, 2, 5, 2.5, 17.0)


def test_extract_anthropic_stream_takes_input_from_start_and_output_from_delta():
    head = (b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":40,'
            b'"cache_read_input_tokens":12,"output_tokens":1}}}\n\n')
    tail = b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":99}}\n\n'
    got = U.extract("text/event-stream", head, tail)
    assert (got["prompt_tokens"], got["completion_tokens"], got["cached_tokens"]) == (40, 99, 12)


def test_extract_missing_usage_is_none_not_zero():
    """Name the Break: recording 0 when unavailable -> summaries read "used no tokens" -> red."""
    got = U.extract("application/json", b'{"choices":[]}', b'{"choices":[]}')
    assert got["prompt_tokens"] is None and got["completion_tokens"] is None and got["cached_tokens"] is None


def test_extract_truncated_large_json_still_finds_trailing_usage():
    """A large non-streaming response with only its tail kept (head truncated) -> usage must still be found in the tail. Name the Break: json.loads on the whole incomplete text -> all None."""
    tail = b'xxxxx"}}],"usage":{"prompt_tokens":5,"completion_tokens":6},"x_mlx_dspark":{"accept_len":3.1}}'
    got = U.extract("application/json", b'{"choices":[{"message":{"content":"', tail, complete=False)
    assert (got["prompt_tokens"], got["completion_tokens"], got["accept_len"]) == (5, 6, 3.1)


def test_record_never_carries_the_body_and_truncates_errors():
    rec = U.record(caller="work", method="POST", path="/v1/chat/completions", status=200, duration_ms=12, ttfb_ms=3,
                   stream=False, model="qwen", req_bytes=10, resp_bytes=20, usage={"prompt_tokens": 1},
                   priority="background", queue="admitted", queue_wait_ms=0, error="e" * 400,
                   now=dt.datetime(2026, 10, 21, 1, 2, 3, tzinfo=dt.timezone.utc))
    assert rec["ts"] == "2026-10-21T01:02:03Z" and rec["prompt_tokens"] == 1 and rec["completion_tokens"] is None
    assert len(rec["error"]) == 300
    assert set(rec) == {"ts", "caller", "method", "path", "status", "duration_ms", "ttfb_ms", "stream", "model",
                        "req_bytes", "resp_bytes", "client_disconnected", "priority", "queue", "queue_wait_ms",
                        "prompt_tokens", "completion_tokens", "cached_tokens", "accept_len", "engine_decode_tps",
                        "error"}


# ═══════════ retention / summary ═══════════
def test_stale_files_by_date_in_name_only():
    names = ["2026-07-01.jsonl", "2026-07-23.jsonl", "2026-10-20.jsonl", "notes.txt", "2026-13-01.jsonl"]
    assert U.stale_files(names, dt.date(2026, 10, 21), 90) == ["2026-07-01.jsonl"]


def test_prune_deletes_only_stale_day_files(tmp_path):
    root = str(tmp_path)
    for day in ("2026-07-01", "2026-10-20"):
        U.append(U.day_path(root, "work", day), {"status": 200})
    U.append(U.denied_path(root, "2026-07-01"), {"status": 403})
    (tmp_path / "usage" / "work" / "keep.txt").write_text("x")
    assert U.prune(root, dt.date(2026, 10, 21), keep_days=90) == 2
    assert sorted(os.listdir(tmp_path / "usage" / "work")) == ["2026-10-20.jsonl", "keep.txt"]


def test_append_writes_private_one_line_records(tmp_path):
    p = U.day_path(str(tmp_path), "work", "2026-10-21")
    U.append(p, {"a": 1})
    U.append(p, {"a": 2})
    assert [json.loads(x) for x in open(p, encoding="utf-8")] == [{"a": 1}, {"a": 2}]
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"


def test_summarize_groups_by_caller(tmp_path):
    root = str(tmp_path)
    day = dt.date(2026, 10, 21)
    U.append(U.day_path(root, "work", day.isoformat()), {"status": 200, "duration_ms": 1500, "prompt_tokens": 10,
                                                         "completion_tokens": 4, "cached_tokens": 2})
    U.append(U.day_path(root, "work", day.isoformat()), {"status": 503, "duration_ms": 10, "completion_tokens": None})
    U.append(U.day_path(root, "gideon", day.isoformat()), {"status": 200, "duration_ms": 500, "completion_tokens": 1})
    U.append(U.day_path(root, "gideon", "2026-10-10"), {"status": 200, "duration_ms": 500, "completion_tokens": 1})
    s = U.summarize(root, days=1, today=day)
    assert s["work"]["requests"] == 2 and s["work"]["errors"] == 1 and s["work"]["usage_unknown"] == 1
    assert s["work"]["prompt_tokens"] == 10 and s["work"]["duration_s"] == 1.5
    assert s["gideon"]["requests"] == 1 and s["gideon"]["completion_tokens"] == 1   # 10-10 is outside the last 1 day
    assert U.summarize(str(tmp_path / "nothing")) == {}


def test_p95_nearest_rank_by_hand():
    assert U.p95([]) is None
    assert U.p95([7]) == 7
    assert U.p95(list(range(1, 21))) == 19          # n=20: ceil(19.0)=19 -> the 19th item
    assert U.p95(list(range(1, 22))) == 20          # n=21:ceil(19.95)=20
    assert U.percentile([5, 1, 3], 50) == 3


def test_summarize_counts_rejections_preemptions_and_queue_p95(tmp_path):
    root, day = str(tmp_path), "2026-10-21"
    rows = [{"status": 200, "queue": "admitted", "queue_wait_ms": w} for w in (10, 20, 30)] + [
        {"status": 503, "queue": "preempted", "queue_wait_ms": 5000},
        {"status": 429, "queue": "full", "queue_wait_ms": 0},
        {"status": 503, "queue": "timeout", "queue_wait_ms": 15000},
        {"status": 503, "queue": "closed", "queue_wait_ms": 1},
        {"status": 200, "queue": None, "queue_wait_ms": None}]
    for r in rows:
        U.append(U.day_path(root, "work", day), r)
    s = U.summarize(root, days=1, today=dt.date(2026, 10, 21))["work"]
    assert (s["rejected"], s["preempted"]) == (3, 1)
    assert s["queue_wait_p95_ms"] == 5000           # only the 4 admitted to the engine count (10/20/30/5000); rejections don't


def test_render_summary_lines():
    assert U.render_summary({}) == ["(no usage records yet)"]
    line = U.render_summary({"work": {"requests": 2, "errors": 1, "prompt_tokens": 10, "cached_tokens": 2,
                                      "completion_tokens": 4, "duration_s": 1.5, "usage_unknown": 1,
                                      "queue_wait_p95_ms": None, "rejected": 0, "preempted": 0}})[0]
    assert line.startswith("work: requests 2 (failed 1)") and "queue p95 —" in line


# ═══════════ scheduler events (`SchedLog`; added after a starvation incident could not be reconstructed) ═══════════
def test_render_event_by_hand_for_every_kind():
    """Name the Break: an event type without a renderer (falls back to raw JSON) / a preemption not saying who preempted and whether due to starvation -> red. Expected values are hand-written."""
    ts = "2026-12-02T15:53:16.120Z"
    cases = [
        ({"event": "admit", "caller": "work", "priority": "batch", "seq": 7, "queue_wait_s": 0.2, "protected": True,
          "shielded": False}, "admitted  work/batch#7  queued 0.2s starvation-protected"),
        ({"event": "release", "caller": "gideon", "priority": "background", "seq": 3, "held_s": 598.2, "done": True},
         "released  gideon/background#3  held 598.2s  ran to completion"),
        ({"event": "preempt", "caller": "gideon", "priority": "background", "seq": 3, "held_s": 15.0,
          "by_caller": "work", "by_priority": "batch", "by_seq": 7, "by_hunger": True},
         "preempted  gideon/background#3 (held 15.0s) <- work/batch#7  because it was starving"),
        ({"event": "timeout", "caller": "work", "priority": "batch", "seq": 5, "waited_s": 30.1, "retry_after_s": 54},
         "timeout  work/batch#5  queued 30.1s, told to retry after 54s"),
        ({"event": "gone", "caller": "work", "priority": "batch", "seq": 6, "waited_s": 2.0},
         "left  work/batch#6  queued 2.0s, client disconnected"),
        ({"event": "starve_start", "caller": "work", "priority": "batch", "waited_s": 300.4},
         "starving  work/batch  this demand period has waited 300.4s"),
        ({"event": "starve_end", "caller": "work", "priority": "batch", "why": "admitted", "waited_s": 306.0},
         "starvation over  work/batch  got a slot, waited 306.0s in total"),
        ({"event": "starve_end", "caller": "work", "priority": "batch", "why": "quiet", "waited_s": 500.0},
         "starvation over  work/batch  stopped arriving for a while, waited 500.0s in total"),
    ]
    for ev, want in cases:
        assert U.render_event(dict(ev, ts=ts)) == ts + " " + want
    assert U.loud({"event": "starve_start"}) and U.loud({"event": "starve_end"})
    assert U.loud({"event": "preempt", "by_hunger": True}) and not U.loud({"event": "preempt", "by_hunger": False})
    assert not U.loud({"event": "admit"}) and not U.loud({"event": "release"})


def test_sched_log_writes_one_line_per_event_and_reads_back_a_window(tmp_path):
    """SchedLog: millisecond timestamps, daily files, `flush` waits for writes; `read_sched` returns only events in the window, in time order, skips bad lines, reads across days.
    Name the Break: written elsewhere / no ts / read-back not filtered by window / only today's file read across days -> red."""
    root = str(tmp_path)
    log = U.SchedLog(root, stderr=io.StringIO())
    log.emit({"event": "admit", "caller": "work", "priority": "batch", "seq": 1})
    log.emit({"event": "starve_start", "caller": "work", "priority": "batch", "waited_s": 301.0})
    assert log.flush(5.0)
    today = dt.datetime.now(dt.timezone.utc).date()
    rows = [json.loads(x) for x in open(U.sched_path(root, today.isoformat()), encoding="utf-8")]
    assert [r["event"] for r in rows] == ["admit", "starve_start"]
    assert rows[0]["ts"].endswith("Z") and len(rows[0]["ts"]) == len("2026-12-02T15:53:16.120Z")
    yday = (today - dt.timedelta(days=1)).isoformat()
    U.append(U.sched_path(root, yday), {"ts": yday + "T23:59:59.000Z", "event": "release"})
    U.append(U.sched_path(root, yday), {"ts": yday + "T00:00:00.000Z", "event": "too-old"})
    with open(U.sched_path(root, yday), "a", encoding="utf-8") as fh:
        fh.write("{broken\n")
    now = dt.datetime.now(dt.timezone.utc)
    got = U.read_sched(root, since=dt.datetime.fromisoformat(yday + "T12:00:00+00:00"), until=now)
    assert [e["event"] for e in got] == ["release", "admit", "starve_start"]
    assert U.read_sched(root, since=now + dt.timedelta(minutes=1)) == []
    assert U.render_sched([]) == ["(no scheduler events in this window)"]


def test_sched_log_writer_survives_a_broken_stderr(tmp_path, monkeypatch):
    """Review finding: a disk write failure followed by a raise while warning to a broken stderr -> the old implementation's thread died. Name the Break: the warning inside except not guarded -> thread dies -> red."""
    class BrokenStderr:
        def write(self, _s):
            raise OSError("broken pipe")

        def flush(self):
            raise OSError("broken pipe")

    def boom(_path, _rec):
        raise RuntimeError("disk failed")
    log = U.SchedLog(str(tmp_path), stderr=io.StringIO())
    monkeypatch.setattr(U, "append", boom)
    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    log.emit({"event": "admit", "caller": "work", "priority": "batch", "seq": 1})
    assert log.flush(5.0)
    first = log._thread
    monkeypatch.undo()
    log.emit({"event": "release", "caller": "work", "priority": "batch", "seq": 1})
    assert log.flush(5.0) and log._thread is first                    # the original thread is still writing (a dead one would be replaced / stuck)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")   # deliberately takes the writer thread down
def test_sched_log_writer_comes_back_after_it_died(tmp_path, monkeypatch):
    """The writer thread taken down by a BaseException (`except Exception` can't catch it) -> the next `emit` restarts it.
    Name the Break: `emit` only starts the thread if never started -> later events pile up in memory, none reach disk (flush times out) -> red."""
    def die(_path, _rec):
        raise SystemExit("thread taken down")
    log = U.SchedLog(str(tmp_path), stderr=io.StringIO())
    monkeypatch.setattr(U, "append", die)
    log.emit({"event": "admit", "caller": "work", "priority": "batch", "seq": 1})
    assert log.flush(5.0)
    log._thread.join(5.0)
    assert not log._thread.is_alive()
    monkeypatch.undo()
    log.emit({"event": "release", "caller": "work", "priority": "batch", "seq": 1})
    assert log.flush(5.0)
    rows = [json.loads(x) for x in open(U.sched_path(str(tmp_path), dt.datetime.now(dt.timezone.utc).date().isoformat()),
                                        encoding="utf-8")]
    assert [r["event"] for r in rows] == ["release"]


def test_read_sched_refuses_to_call_an_unreadable_day_empty(tmp_path):
    """Review finding: a file that exists but cannot be read (permissions / is a directory) ≠ no events that day. Name the Break: swallowing OSError -> empty read-back that looks like "all fine"."""
    today = dt.datetime.now(dt.timezone.utc)
    os.makedirs(U.sched_path(str(tmp_path), today.date().isoformat()))       # that day's "file" is a directory: open raises IsADirectoryError
    with pytest.raises(OSError):
        U.read_sched(str(tmp_path), since=today - dt.timedelta(minutes=5), until=today)
    assert U.read_sched(str(tmp_path / "nothing"), since=today - dt.timedelta(minutes=5), until=today) == []
