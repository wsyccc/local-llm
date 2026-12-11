# `Client.run` blanks the text when the answer is still invalid after one correction - to see what the model last wrote, record it yourself in `validate`

## Symptom
After one correction round `run()` is still invalid: `text = ""`, `failure=invalid_output`, and `problems` holds only the list of problems. The caller cannot see the
version the model wrote and **cannot tell whether the check is too strict or the model did not comply** (2026-10-21: a draft for a product was rejected in both rounds
for "remove 'deploy'", and without the original text there was no way to decide whether to relax the check).

## Root cause
Intentional: invalid text must never flow along with the result to anything user-facing; the cost is not seeing it while troubleshooting.

## Rule
- `validate` is a closure supplied by the caller, and `Client.run` calls it once per round with **that round's text** (`src/local_llm/client/core.py::Client.run`) =>
  to keep evidence, record it there: `seen = []; def validate(t): seen.append(t); return check(t)`; when invalid, send `seen[-1]` only to the terminal /
  troubleshooting log - never outward.
- Do not keep the text in `Result.text` for troubleshooting (callers would use it as-is).

## Locks
- Lock: tests/test_pitfalls_client.py::test_run_validate_sees_every_rounds_text_though_the_result_is_blanked
- Lock: tests/test_client.py::test_run_gives_up_after_one_correction
- Mutation: `run-skips-validating-the-correction`

## Source
- agent-dev-harness knowledge card `localllm-run-blanks-the-text-on-invalid-output` (verified 2026-10-21)
