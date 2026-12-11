# Over-long fields in batch drafting: a correction round rarely shortens them - splitting the batch in half and re-asking works; a token cap alone just truncates

## Symptom
- 2026-10-21 document-ingestion batch run (20 source items per batch): of 33 first-round calls, 4 batches were "still invalid after one correction", almost all with
  "exceeds the length limit: write shorter" - the correction round went from 274 to 271 characters, 215 to 209, **never really shorter** (it had packed several
  facts on one topic into one card; shorter = dropping facts, and it preferred not to change).
- With only a token cap in the prompt: both rounds filled `max_tokens`, were truncated, and the JSON was never closed -> `invalid_output` (a 68 KB log summary, 187 s wasted).

## Root cause
The model can count items but not tokens; when the correction note only says "JSON not closed", it does not know the cause was "too long, truncated".

## Rule
- This library corrects **at most once** (`src/local_llm/client/core.py::Client.run`) and then hands back to the caller - the caller decides the next step:
  **split the batch in half** and ask each half once (stop after one level of splitting; what still fails is recorded as failed and rerun from cache). Never split
  indefinitely, never loosen the limit until "it always passes".
- When the answer hits `max_tokens` and is truncated, `run` puts "too long, truncated - write shorter" first in the correction note (`_with_truncation`); a truncated
  answer counts as invalid even if validate accepts it.
- Express length requirements to the model as "at most N items per level x M characters each", not just as a token count.

## Locks
- Lock: tests/test_client.py::test_run_gives_up_after_one_correction
- Lock: tests/test_client.py::test_run_tells_the_model_it_was_cut_off_not_just_that_json_is_broken
- Lock: tests/test_client.py::test_truncated_answer_fails_validation_even_if_the_validator_is_happy

## Source
- agent-dev-harness knowledge card `qwen-correction-round-rarely-shortens-split-the-batch` (verified 2026-10-21)
- agent-dev-harness `docs/design/localllm.md` §5 / §8 "pitfalls of the second version"
