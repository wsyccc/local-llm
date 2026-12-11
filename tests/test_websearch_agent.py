# -*- coding: utf-8 -*-
"""Web search for the model: `agent/websearch.py` (tool + answer judging + one bounded correction). End to end: real proxy -> fake engine (scripted: first `tool_calls`,
then the answer) + real search gate -> injected ssh. Design doc docs/design/websearch.md section 6. Expected values written by hand. Never touches the NAS or a real engine.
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
from local_llm.agent import toolloop as TL  # noqa: E402
from local_llm.agent import websearch as WS  # noqa: E402

GOOD = "https://developer.contoso.example/docs/issuing-physical-cards"
OTHER = "https://www.contoso.example/"
ASK = [{"role": "user", "content": "Can Contoso issue physical cards?"}]
HITS = LS.searx_out([{"url": GOOD, "title": "Issuing Physical Cards", "content": "physical cards"},
                     {"url": OTHER, "title": "Contoso"}])


def _search_call(q="Contoso physical card", cid="c1"):
    return LS.ok_json("", finish="tool_calls", tool_calls=[
        {"id": cid, "type": "function", "function": {"name": "web_search", "arguments": json.dumps({"query": q})}}])


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(script, *ssh_outs):
        e = LS.FakeEngine(script)
        fake = LS.FakeSsh(*(ssh_outs or (HITS,)))
        home = tmp_path / ("s%d" % len(made))
        home.mkdir()
        s = LS.Stack(home, e, callers=LS.ws_callers(), web_search=dict(LS.WS_BACKEND), web_search_run=fake)
        made.append((s, e))
        return s, e, fake
    yield make
    for s, e in made:
        s.close()
        e.close()


def _run(s, max_steps=4):
    return WS.run(LS.Kit().client(s.base_url), ASK, purpose="t.ask-web", max_tokens=400, budget_s=60,
                  priority="interactive", max_steps=max_steps, search_budget_s=20)


def test_run_searches_then_answers_citing_a_returned_url(stack):
    """Change that turns it red: rules not in the system message / results without the untrusted declaration / query not passed to the search / citation not detected / ledger contains the query or results."""
    s, e, fake = stack([_search_call(), LS.ok_json("Yes, see %s ." % GOOD)])
    ans = _run(s)
    assert ans.ok and ans.valid and ans.why == "" and ans.corrected == 0
    assert ans.text == "Yes, see %s ." % GOOD
    assert ans.cited == [{"url": GOOD, "title": "Issuing Physical Cards"}]
    assert ans.searches == {"attempted": 1, "ok": 1, "failed": []}
    assert json.loads(fake.calls[0]["data"]) == {"q": "Contoso physical card"}
    first, second = e.bodies()
    assert first["messages"][0] == {"role": "system", "content": WS.SYSTEM_RULES}
    assert [t["function"]["name"] for t in first["tools"]] == ["web_search"]
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "c1"
    assert tool_msg["content"].startswith(WS.UNTRUSTED_HEADER) and GOOD in tool_msg["content"]
    assert ans.loop.calls == [{"name": "web_search", "ok": True, "error": "", "chars": len(tool_msg["content"])}]


def test_uncited_answer_gets_one_correction(stack):
    s, e, _ = stack([_search_call(), LS.ok_json("They can issue physical cards."), LS.ok_json("They can issue physical cards (%s)" % GOOD)])
    ans = _run(s)
    assert ans.ok and ans.corrected == 1 and ans.cited == [{"url": GOOD, "title": "Issuing Physical Cards"}]
    third = e.bodies()[2]
    assert third["messages"][-1] == {"role": "user", "content": WS.FIX_UNCITED}
    assert third["messages"][-2]["content"] == "They can issue physical cards." and third["tool_choice"] == "none"   # fix from existing results, never search again


def test_still_uncited_after_one_correction_is_invalid_and_blanked(stack):
    """Change that turns it red: more than one correction / non-conforming body handed out after the correction / failure class not invalid_output."""
    s, e, _ = stack([_search_call(), LS.ok_json("Yes."), LS.ok_json("Still yes.")])
    ans = _run(s)
    assert (ans.ok, ans.valid, ans.why, ans.failure, ans.text) == (False, False, "uncited", "invalid_output", "")
    assert ans.loop.messages[-1] == {"role": "assistant", "content": "Still yes."}          # read this when troubleshooting
    assert len(e.seen) == 3


def test_answer_without_searching_is_corrected_to_search_first(stack):
    s, e, fake = stack([LS.ok_json("I think so."), _search_call(), LS.ok_json("Yes, see %s" % OTHER)])
    ans = _run(s)
    assert ans.ok and ans.corrected == 1 and [c["url"] for c in ans.cited] == [OTHER] and len(fake.calls) == 1
    assert e.bodies()[1]["messages"][-1] == {"role": "user", "content": WS.FIX_NOT_SEARCHED}


def test_not_searched_goes_to_search_and_still_keeps_the_last_step_for_an_answer(stack):
    """Answered without searching -> correction goes to search; that part also only gets up to the second-to-last step, and if still searching the last step answers with tools off. Change that turns it red: the correction gives all steps to tools
    (searching forever, no answer at all) / tools still on in the last step."""
    s, e, fake = stack([LS.ok_json("I think so."), _search_call("a", "c1"), _search_call("b", "c2"),
                        LS.ok_json("see %s" % GOOD)])
    ans = _run(s, max_steps=4)
    assert ans.ok and ans.corrected == 1 and ans.loop.steps == 4 and len(fake.calls) == 2
    b = e.bodies()
    assert b[1]["messages"][-1] == {"role": "user", "content": WS.FIX_NOT_SEARCHED} and b[1]["tool_choice"] == "auto"
    assert b[3]["messages"][-1] == {"role": "user", "content": WS.FIX_ANSWER_NOW} and b[3]["tool_choice"] == "none"


def test_not_searched_with_only_one_step_left_is_not_corrected(stack):
    """max_steps=2 and it answered in the first step: 1 remaining step is not enough to "search + answer". Change that turns it red: fixing anyway -> one wasted search and a guaranteed max_steps (the NAS backend should be spared)."""
    s, e, fake = stack([LS.ok_json("I think so."), _search_call(), LS.ok_json("see %s" % GOOD)])
    ans = _run(s, max_steps=2)
    assert (ans.ok, ans.why, ans.corrected, len(e.seen), fake.calls) == (False, "not_searched", 0, 1, [])


def test_failed_search_goes_back_to_the_model_and_is_not_corrected(stack):
    """Change that turns it red: a search failure swallowed as "no results" / the model not told / a correction round despite a broken backend (asking again would be broken too)."""
    s, e, _ = stack([_search_call(), LS.ok_json("Nothing found.")], LS.searx_out([], unresponsive=[("google", "denied")]))
    ans = _run(s)
    assert (ans.ok, ans.why, ans.failure) == (False, "no_search_succeeded", "invalid_output")
    assert ans.searches == {"attempted": 1, "ok": 0, "failed": ["search_inconclusive"]} and len(e.seen) == 2
    tool_msg = e.bodies()[1]["messages"][-1]["content"]
    assert "search failed" in tool_msg and "search_inconclusive" in tool_msg and "do not make things up" in tool_msg
    assert ans.loop.calls[0]["ok"] is False and ans.loop.calls[0]["error"] == "WebSearchFailed"


def test_empty_but_conclusive_results_accept_an_honest_no(stack):
    s, e, _ = stack([_search_call(), LS.ok_json("No relevant information found.")], LS.searx_out([]))
    ans = _run(s)
    assert ans.ok and ans.cited == [] and WS.NO_RESULTS_LINE in e.bodies()[1]["messages"][-1]["content"]


def test_last_step_is_kept_for_an_answer_with_tools_off(stack):
    """Change that turns it red: steps run out while the model keeps searching, with no answer at all / tools still on in the last step / the model not told to stop searching."""
    s, e, fake = stack([_search_call("a", "c1"), _search_call("b", "c2"), _search_call("c", "c3"),
                        LS.ok_json("No reliable information on Example Cloud; the closest is %s" % OTHER)])
    ans = _run(s, max_steps=4)
    assert ans.ok and ans.corrected == 1 and ans.loop.steps == 4 and len(fake.calls) == 3
    last = e.bodies()[3]
    assert last["tool_choice"] == "none" and last["messages"][-1] == {"role": "user", "content": WS.FIX_ANSWER_NOW}
    assert [b.get("tool_choice") for b in e.bodies()[:3]] == ["auto", "auto", "auto"]


def test_still_calling_tools_on_the_answer_step_is_invalid_and_does_not_search(stack):
    """The engine ignored tool_choice=none and the model called search again in the "answer only" step. Change that turns it red: that step really searches (the NAS backend should be spared)."""
    s, _, fake = stack([_search_call("a", "c1"), _search_call("b", "c2")])
    ans = _run(s, max_steps=2)
    assert (ans.ok, ans.why, ans.failure, ans.stop_reason, ans.corrected) == (False, "max_steps", "invalid_output",
                                                                              "max_steps", 1)
    assert len(fake.calls) == 1 and ans.searches["attempted"] == 1
    with pytest.raises(ValueError):
        _run(s, max_steps=1)


def test_callers_tools_mix_in(stack):
    seen = []
    weather = TL.Tool("get_weather", "Get the weather", {"type": "object", "properties": {"city": {"type": "string"}},
                                                "required": ["city"]}, lambda city: seen.append(city) or "sunny")
    s, e, _ = stack([_search_call(), LS.ok_json("see %s" % GOOD)])
    ans = WS.run(LS.Kit().client(s.base_url), ASK, purpose="t.ask-web", max_tokens=400, budget_s=60,
                 priority="interactive", max_steps=4, search_budget_s=20, extra_tools=[weather])
    assert ans.ok and [t["function"]["name"] for t in e.bodies()[0]["tools"]] == ["web_search", "get_weather"]


# ═══════════ Pure functions ═══════════
def test_judge_by_hand():
    urls = [GOOD, OTHER]
    assert WS.judge("x", attempted=0, succeeded=0, seen_urls=[]) == (False, "not_searched", [])
    assert WS.judge("x", attempted=2, succeeded=0, seen_urls=[]) == (False, "no_search_succeeded", [])
    assert WS.judge("see https://www.contoso.example home page", attempted=1, succeeded=1, seen_urls=urls) == \
        (True, "", [OTHER])                                            # trailing / does not matter
    assert WS.judge("not written", attempted=1, succeeded=1, seen_urls=urls) == (False, "uncited", [])
    assert WS.judge("honestly: nothing found", attempted=1, succeeded=1, seen_urls=[]) == (True, "", [])
    assert WS.cited("%s and %s and %s" % (OTHER, GOOD, GOOD), urls) == [GOOD, OTHER]   # result order, deduplicated


def test_cited_matches_whole_urls_not_prefixes():
    """Measured 2026-11-01 on friday: the answer only wrote examplepay.com.cn, and substring matching also counted examplepay.com as cited. Change that turns it red: back to substring matching /
    markdown links, CJK punctuation as URL end, or percent-decoded CJK URLs not recognized. (The Chinese answer texts below are deliberate: they test CJK punctuation and decoding.)"""
    com, cn = "https://www.examplepay.com/", "https://www.examplepay.com.cn/"
    baike = "https://baike.baidu.com/item/%E7%A4%BA%E4%BE%8B%E4%BA%91/12345678"
    assert WS.cited("出处:- %s" % cn, [com, cn]) == [cn]
    assert WS.cited("see https://www.examplepay.com/zh/about page", [com]) == []
    assert WS.cited("[官网](%s)、<https://www.examplepay.com>。" % cn, [com, cn]) == [com, cn]
    assert WS.cited("百科:https://baike.baidu.com/item/示例云/12345678。", [baike]) == [baike]
    assert WS.cited("**%s**," % GOOD, [GOOD]) == [GOOD]


def test_cited_keeps_parentheses_and_reserved_escapes():
    """Change that turns it red: a returned URL with parentheses / quotes / brackets / CJK text copied verbatim still judged uncited / `%2F` decoded too (different resources equated) /
    `Mercury` counted as cited because of `Mercury_(planet)` (underscore treated as URL end)."""
    wiki = "https://en.wikipedia.org/wiki/Mercury_(planet)"
    short = "https://en.wikipedia.org/wiki/Mercury"
    assert WS.cited("见 %s。" % wiki, [wiki]) == [wiki]  # CJK full stop must end the URL
    assert WS.cited("[Mercury](%s)" % wiki, [short, wiki]) == [wiki]
    ender = "https://en.wikipedia.org/wiki/Ender's_Game"
    arr = "https://a.example/q?a[]=1"
    assert WS.cited("see %s and |%s|" % (ender, arr), [ender, arr]) == [ender, arr]
    baike = "https://baike.baidu.com/item/%E7%A4%BA%E4%BE%8B%E4%BA%91%EF%BC%88%E5%85%AC%E5%8F%B8%EF%BC%89/1"
    assert WS.cited("百科:https://baike.baidu.com/item/示例云（公司）/1。", [baike]) == [baike]  # CJK text + full-width parens on purpose
    assert WS.cited("see https://a.example/x/y", ["https://a.example/x%2Fy"]) == []
    assert WS.cited("see https://a.example/x%2fy", ["https://a.example/x%2Fy"]) == []          # case is not normalized either: better a missed citation


class _FakeClient:
    """Fake client without the proxy: `chat` returns scripted `Result`s, `web_search` returns a `WebSearchResult` and moves the clock forward (simulating a 429 backoff eating the budget)."""

    def __init__(self, chats, *, search_costs_s=0.0, results=()):
        from local_llm.client import core as CL  # noqa: PLC0415
        from local_llm.client import websearch as WSC  # noqa: PLC0415
        self.CL, self.WSC = CL, WSC
        self.t, self.chats, self.cost, self.results = 100.0, list(chats), search_costs_s, list(results)
        self.searches = []

    def clock(self):
        return self.t

    def chat(self, msgs, **kw):
        return self.chats.pop(0)

    def web_search(self, query, *, purpose, budget_s):
        self.searches.append(budget_s)
        self.t += self.cost
        return self.WSC.WebSearchResult(ok=True, query=query, results=list(self.results))


def _tool_step(CL):
    return CL.Result(ok=True, text="", finish_reason="tool_calls", tool_calls=[
        {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "q"}'}}])


@pytest.mark.parametrize("results", [(), ({"url": GOOD, "title": "t", "content": "c", "engines": []},)])
def test_budget_running_out_after_a_search_is_not_an_answer(results):
    """The tool loop stops right after a "tool call" step because the budget ran out (stop_reason=timeout): that step's Result is ok with an empty body. Change that turns it red:
    judging that -> an empty-result search reported as success with text="" (pitfall card toolloop-stop-keeps-the-last-tool-step)."""
    from local_llm.client import core as CL  # noqa: PLC0415
    c = _FakeClient([_tool_step(CL)], search_costs_s=58.0, results=results)
    ans = WS.run(c, ASK, purpose="t.ask-web", max_tokens=400, budget_s=60, priority="interactive", max_steps=4,
                 search_budget_s=45)
    assert (ans.ok, ans.why, ans.failure, ans.stop_reason, ans.text, ans.corrected) == (
        False, "timeout", "timeout", "timeout", "", 0)


def test_budget_running_out_before_the_answer_step_is_a_timeout():
    """Searching all along, and the budget is gone when the "tools off, answer only" step comes. Change that turns it red: reported as max_steps / invalid_output (looks like the model disobeyed)."""
    from local_llm.client import core as CL  # noqa: PLC0415
    c = _FakeClient([_tool_step(CL), _tool_step(CL), _tool_step(CL)], search_costs_s=19.0,
                    results=({"url": GOOD, "title": "t", "content": "c", "engines": []},))
    ans = WS.run(c, ASK, purpose="t.ask-web", max_tokens=400, budget_s=60, priority="interactive", max_steps=4,
                 search_budget_s=45)
    assert (ans.ok, ans.why, ans.failure, ans.corrected, ans.searches["ok"]) == (False, "timeout", "timeout", 0, 3)


def test_empty_query_from_the_model_is_not_a_search():
    c = _FakeClient([])
    ws = WS.WebSearch(c, purpose="t.x", budget_s=45)
    with pytest.raises(WS.WebSearchFailed):
        ws("   ")
    assert (ws.attempted, ws.failures, c.searches) == (0, [], [])


def test_answered_requires_a_finished_answer_not_a_tool_step():
    from local_llm.client import core as CL  # noqa: PLC0415
    done = TL.LoopResult(CL.Result(ok=True, text="x", finish_reason="stop"), 1, [], [], "complete")
    tool = TL.LoopResult(_tool_step(CL), 2, [], [], "timeout")
    assert TL.answered(done) and not TL.answered(tool)
    assert not TL.answered(TL.LoopResult(_tool_step(CL), 2, [], [], "complete"))
    assert not TL.answered(TL.LoopResult(CL.Result(failure="timeout"), 1, [], [], "timeout"))


def test_each_search_is_clipped_to_what_is_left_of_the_whole_budget():
    """Change that turns it red: a single search budgeted only by `search_budget_s`, not clipped to the overall remaining budget (one 429 backoff blows through the whole run)."""
    from local_llm.client import core as CL  # noqa: PLC0415
    c = _FakeClient([])
    ws = WS.WebSearch(c, purpose="t.x", budget_s=45, deadline=c.t + 12.5)
    ws("q")
    c.t += 11.0
    with pytest.raises(WS.WebSearchFailed):
        ws("q")                                                      # only 1.5s left: not enough for an attempt, not sent
    assert c.searches == [12.5] and ws.failures == [CL.FAIL_TIMEOUT] and ws.attempted == 2


def test_with_rules_merges_into_the_callers_system_message():
    got = WS.with_rules([{"role": "system", "content": "You are Gideon."}, {"role": "user", "content": "hi"}])
    assert got == [{"role": "system", "content": WS.SYSTEM_RULES + "\n\nYou are Gideon."}, {"role": "user", "content": "hi"}]
    assert WS.with_rules([{"role": "user", "content": "hi"}])[0] == {"role": "system", "content": WS.SYSTEM_RULES}
    parts = WS.with_rules([{"role": "system", "content": [{"type": "text", "text": "You are Gideon."}]}])
    assert parts == [{"role": "system", "content": [{"type": "text", "text": WS.SYSTEM_RULES + "\n\n"},
                                                    {"type": "text", "text": "You are Gideon."}]}]


def test_tool_schema_uses_single_types_only():
    """The engine's streaming tool-call parser crashes on union types (docs/design/agent.md section 6 item 1)."""
    assert TL.union_type_paths(WS.TOOL_PARAMETERS) == []
    assert WS.WebSearch(object(), purpose="t.x", budget_s=5).tool().spec()["function"]["name"] == "web_search"
    with pytest.raises(ValueError):
        WS.WebSearch(object(), purpose="t.x", budget_s=0)


def test_render_marks_results_untrusted_and_lists_failed_engines():
    txt = WS.render([{"title": "T", "url": GOOD, "content": "C"}], ["google:denied"])
    assert txt == "\n".join([WS.UNTRUSTED_HEADER, "[1] T\n    %s\n    C" % GOOD, "some engines failed: google:denied"])
    assert WS.render([]) == WS.UNTRUSTED_HEADER + "\n" + WS.NO_RESULTS_LINE
