# When the tool loop stops right after a tool-call step, `out.result` is that step's ok result with empty text: check `stop_reason` before judging the answer

Also in: websearch

## Symptom (2026-11-01 adversarial review of local_llm 0.4.0 web search, reproduced with a fake client)
- The model called `web_search`; the search hit a 429 and waited out most of the budget per Retry-After; before the next step there wasn't enough budget left for another attempt →
  `toolloop.run` returned `stop_reason="timeout"` with `out.result.ok == True`, `text == ""`, and non-empty `tool_calls` (that is, the tool-call step).
- Feeding it to "does the answer cite the returned URLs": with empty search results `judge` said "valid" → `ans.ok=True`, `ans.text=""` — an unjudgeable result that looks like a pass;
  with non-empty results it reported `uncited`, masking the real cause (budget exhausted).

## Root cause
`src/local_llm/agent/toolloop.py::run`, when the budget or step count runs out, returns **the last `chat` result** as is (`LoopResult.result`),
and records the stop reason separately in `LoopResult.stop_reason` (`timeout` / `max_steps`). That step itself succeeded; it just isn't an answer.

## Rule
- Before using a `toolloop.run` result, ask `src/local_llm/agent/toolloop.py::answered(out)` (got an answer = result ok + stop reason complete / truncated +
  no tool_calls; the criterion lives only there, ⛔ don't write a second copy in callers).
- The web-search layer judges exactly that way: `src/local_llm/agent/websearch.py::_verdict` (`timeout` → `failure = timeout`, ⛔ never reaches `judge`).
- Other callers (Gideon / the dev harness using the tool loop) likewise: looking only at `out.result.ok` treats "stopped on a tool step" as an empty answer.

## Locks
- Lock: tests/test_websearch_agent.py::test_budget_running_out_after_a_search_is_not_an_answer
- Lock: tests/test_websearch_agent.py::test_answered_requires_a_finished_answer_not_a_tool_step
- Mutation: `ws-verdict-trusts-the-tool-step` in `devtools/mutation-specs/pitfalls.json`

## Source
- Adversarial code review of the web-search change, round 1 (two independent reviewers each caught it).
- Design docs: `docs/design/agent.md` §2 (the `max_steps` / `timeout` stop reasons), `docs/design/websearch.md` §6.1.
