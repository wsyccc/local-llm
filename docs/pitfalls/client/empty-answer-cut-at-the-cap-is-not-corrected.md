# If the first round hits the output cap without writing a single character of answer (thinking used up `max_tokens`), a correction round would be truncated again - `Client.run` returns `invalid_output` directly

## Symptom
- 2026-11-06 on server, a caller's chat drafting (thinking `medium`, background priority, `Client.run`): most first rounds were `finish_reason=length` with an empty answer
  (thinking had filled the output cap); `run` still did a correction round - the assistant turn in the correction prompt was an empty string, thinking level and
  `max_tokens` unchanged, so round two thought up to the cap again and was truncated again, wasting a whole engine round (~300 s) per batch.
- The old correction note also said "the answer hit the output cap and was truncated - write shorter": no answer had been written, so "shorter" made no sense.

## Root cause
`src/local_llm/client/core.py::Client.run` corrected whenever validation reported a problem, without distinguishing "there is an answer but it is invalid" (worth
correcting) from "no answer, the cap was consumed by thinking" (a correction prompt cannot change how long it thinks).

## Rule
- The check is `core.empty_cut`. If true -> `run` does not correct and returns `invalid_output` directly (`corrected=0`, empty `text`); the first problem in the list
  says the cap was hit, and that thinking consumed it when there is a thinking section (`core._with_truncation` / `_empty_cut_note`).
- `validate` is still called once with the first-round text (blank): callers rely on it to record the first round (e.g. to detect "empty first answer", skip
  archiving and split the batch).
- The next step belongs to the caller: raise `max_tokens` / lower the thinking level / use smaller batches. Never auto-raise `max_tokens` and re-ask inside the
  library (the output cap is the caller's decision).
- An empty answer that finished normally (`stop`) does not count: there is no evidence that asking again would also be empty, so it is corrected once as usual.

## Locks
- Lock: tests/test_client.py::test_run_does_not_correct_an_empty_answer_cut_at_the_output_cap
- Lock: tests/test_client.py::test_run_still_corrects_an_empty_answer_that_was_not_cut
- Lock: tests/test_client.py::test_empty_cut_is_only_a_blank_answer_cut_at_the_cap
- Lock: tests/test_client.py::test_run_blanks_a_whitespace_only_cut_answer
- Mutation: `client-corrects-an-empty-cut-answer` · `client-skips-correcting-any-empty-answer` · `client-empty-cut-says-write-shorter`
  · `client-empty-cut-ignores-whitespace` · `client-empty-cut-ignores-tool-calls` · `client-empty-cut-always-blames-thinking`
  · `client-empty-cut-keeps-the-text`

## Source
- 2026-11-06: chat drafting on server, investigated through the caller's model-call ledger.
- Live check (2026-11-07, Mac mini directly to the friday proxy, 0.6.0 client, background priority + thinking medium, `max_tokens=64`, a proof question that
  needs reasoning): one request in 2.9 s, `finish_reason=length`, empty text, 216 characters of thinking, `completion_tokens=64` => `invalid_output`,
  `corrected=0`, the engine received only this one request; `validate` was called once (with an empty string).
