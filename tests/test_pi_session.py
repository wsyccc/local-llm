# -*- coding: utf-8 -*-
"""`local_llm.agent.pi.session`: end-to-end "have the local model do a multi-step task with Pi" (CLI `local-llm pi run`).

Fake Pi = a Python script (handed to runner as node + cli): reads the relay URL from this round's config dir and the one-time token from env, sends one request through the relay,
and writes the answer into the event stream as the last assistant message -- relay -> fake proxy (`llmstack.FakeEngine`) all real. Each test states the "change that turns it red".
"""
from __future__ import annotations

import json
import os
import sys

_T = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(os.path.dirname(_T), "src"), _T):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

import llmstack as LS  # noqa: E402
from local_llm import cli as CLI  # noqa: E402
from local_llm.agent.pi import session as SE  # noqa: E402

KEY = "sk-" + "work-session-test-key"
ANSWER = "line 3 of the hosts file is localhost"
REPLY = ("sse", LS.sse({"choices": [{"delta": {"content": ANSWER}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                       {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 9}}))

FAKE_PI = r'''
import json, os, sys, urllib.request
agent_dir = os.environ["PI_CODING_AGENT_DIR"]
prov = json.load(open(os.path.join(agent_dir, "models.json")))["providers"]["local"]
token = os.environ[prov["apiKey"][1:]]
req = urllib.request.Request(prov["baseUrl"] + "/chat/completions", method="POST",
                             data=json.dumps({"stream": True, "messages": [{"role": "user", "content": sys.argv[-1]}]}).encode(),
                             headers={"authorization": "Bearer " + token, "content-type": "application/json"})
raw = urllib.request.urlopen(req, timeout=20).read().decode()
text = ""
for ln in raw.splitlines():
    if ln.startswith("data:") and "[DONE]" not in ln:
        for ch in json.loads(ln[5:]).get("choices") or []:
            text += (ch.get("delta") or {}).get("content") or ""
print(json.dumps({"type": "turn_start"}), flush=True)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                                      "content": [{"type": "text", "text": text}]}}), flush=True)
print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
'''


def _ensure_fake(tmp_path):
    p = tmp_path / "fakepi.py"
    p.write_text(FAKE_PI, encoding="utf-8")
    return lambda **_k: {"ok": True, "node": sys.executable, "cli": str(p), "why": ""}


def test_thinking_for_by_hand():
    """Experiment E2 table (agent.md section 3.2): short Q&A / extraction / screenshot = off; changing code / fixing / troubleshooting = medium. Server does not accept that level -> error, never substitute another level.
    Name the Break: table inverted / server capabilities not checked / an unknown kind silently given a level."""
    eff = ("low", "medium", "xhigh")
    assert [SE.thinking_for(k, eff) for k in ("qa", "extract", "screenshot")] == ["off", "off", "off"]
    assert [SE.thinking_for(k, eff) for k in ("code", "fix", "debug")] == ["medium", "medium", "medium"]
    with pytest.raises(ValueError):
        SE.thinking_for("code", ("low", "xhigh"))
    with pytest.raises(ValueError):
        SE.thinking_for("chat", eff)
    assert SE.thinking_for("qa", ()) == "off", "thinking off needs no level from the server"


def test_last_assistant_text_takes_the_last_assistant_message(tmp_path):
    p = tmp_path / "ev.jsonl"
    rows = [{"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "first turn"}]}},
            {"type": "message_end", "message": {"role": "user", "content": "do not pick me"}},
            "not JSON",
            {"type": "message_end", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "last "}, {"type": "text", "text": "message"}]}}]
    p.write_text("\n".join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    assert SE.last_assistant_text(str(p)) == "last message"
    assert SE.last_assistant_text(str(tmp_path / "nope.jsonl")) == ""


def test_run_once_end_to_end_through_the_relay(tmp_path):
    """Pi (fake) -> relay -> fake proxy end to end: priority / thinking level pinned into the request as given, the real key only reaches upstream, the answer comes back in `final_text`, the relay counted 1 request.
    Name the Break: session not starting the relay / not writing the config / not giving Pi the token / not getting the last message / wrong ok."""
    up = LS.FakeEngine([REPLY], caps=LS.caps_dict(tmp_path))
    try:
        client = LS.Kit(keys=(KEY,)).client(up.base_url)
        res = SE.run_once(client, prompt="read line 3 of /etc/hosts", cwd=str(tmp_path), priority="background",
                          thinking="medium", workdir=str(tmp_path / "w"), deadline_s=60, max_requests=3,
                          ensure=_ensure_fake(tmp_path))
    finally:
        up.close()
    assert res["ok"] and res["stage"] == "run" and res["final_text"] == ANSWER, res
    assert res["relay"]["totals"]["requests"] == 1 and res["stats"]["settled"]
    sent = up.seen[0]
    assert sent["headers"].get("authorization") == "Bearer " + KEY
    assert sent["body"]["reasoning_effort"] == "medium" and sent["body"]["enable_thinking"] is True
    assert KEY not in (tmp_path / "w" / SE.RELAY_LOG).read_text(encoding="utf-8")
    for name in ("models.json", "settings.json"):
        assert KEY not in (tmp_path / "w" / SE.AGENT_DIR / name).read_text(encoding="utf-8")


def test_run_once_stops_at_the_step_that_failed(tmp_path):
    """Pi cannot be installed -> stops at install, relay not started; server rejects the level -> stops at relay. Name the Break: failure swallowed as ok / raised."""
    client = LS.Kit(keys=(KEY,)).client("http://127.0.0.1:9/v1")
    r1 = SE.run_once(client, prompt="x", cwd=str(tmp_path), priority="background", thinking="off", workdir=str(tmp_path / "a"),
                     deadline_s=5, max_requests=1, ensure=lambda **_k: {"ok": False, "why": "no node"})
    assert (r1["ok"], r1["stage"]) == (False, "install") and "no node" in r1["why"]
    up = LS.FakeEngine([REPLY], caps=LS.caps_dict(tmp_path))
    try:
        client2 = LS.Kit(keys=(KEY,)).client(up.base_url)
        r2 = SE.run_once(client2, prompt="x", cwd=str(tmp_path), priority="background", thinking="high",
                         workdir=str(tmp_path / "b"), deadline_s=5, max_requests=1, ensure=_ensure_fake(tmp_path))
    finally:
        up.close()
    assert (r2["ok"], r2["stage"]) == (False, "relay") and "thinking" in r2["why"] and up.seen == []
    with pytest.raises(ValueError):
        SE.run_once(client, prompt=" ", cwd=".", priority="background", thinking="off", workdir=str(tmp_path / "c"),
                    deadline_s=5, max_requests=1)


def test_cli_pi_run_wants_exactly_one_of_kind_or_thinking(capsys):
    """Name the Break: silently running with some level when neither is given (no defaults) / silently picking one when both are given."""
    base = ["pi", "run", "--base-url", "http://127.0.0.1:9/v1", "--key-file", "/nope", "--caller", "work",
            "--priority", "background", "--cwd", ".", "--prompt", "x", "--deadline-s", "5", "--max-requests", "1"]
    assert CLI.main(base) == CLI.RC_USAGE
    assert CLI.main(base + ["--kind", "qa", "--thinking", "off"]) == CLI.RC_USAGE
    assert "exactly one of --kind" in capsys.readouterr().err


def test_run_once_reports_a_run_that_did_not_settle(tmp_path):
    """Pi exits 0 but never reaches the end (no agent_settled in the event stream: interrupted by its own error) -> ok=False and why says so.
    Name the Break: looking only at the exit code / treating an unfinished run as done."""
    p = tmp_path / "fakepi_nosettle.py"
    p.write_text("import json\nprint(json.dumps({'type': 'turn_start'}), flush=True)\n"
                 "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'errorMessage': 'boom',"
                 " 'content': []}}), flush=True)\n", encoding="utf-8")
    up = LS.FakeEngine([REPLY], caps=LS.caps_dict(tmp_path))
    try:
        client = LS.Kit(keys=(KEY,)).client(up.base_url)
        res = SE.run_once(client, prompt="x", cwd=str(tmp_path), priority="background", thinking="off",
                          workdir=str(tmp_path / "w"), deadline_s=30, max_requests=2,
                          ensure=lambda **_k: {"ok": True, "node": sys.executable, "cli": str(p), "why": ""})
    finally:
        up.close()
    assert res["rc"] == 0 and res["stage"] == "run" and res["ok"] is False and "boom" in res["why"], res
