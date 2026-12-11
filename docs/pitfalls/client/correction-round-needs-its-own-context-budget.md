# "Correct once on validation failure": the second round resends the first answer - material packed to the single-round budget overflows the window on round two

## Symptom (2026-10-21 on rusty, a 66 KB pm2 log)
The material was trimmed to exactly fill "window - output cap - margin"; the first answer failed validation -> correction round = original messages + first answer +
correction note, estimated at 31,376 > budget 30,244 -> the client refused to send (`context_overflow`). The first round's 100 s (60 s prefill + decode) was wasted
and the job had to move to another model.

## Root cause
The budget was computed from the **first** round, but in a "retry with the previous output after failure" loop the last round is the largest.

## Rule
- For calls that may correct (`Client.run`), pack the first round's material to `src/local_llm/client/core.py::run_input_budget(max_tokens, window=…)`
  (= the single-round budget minus another `max_tokens` and the correction note's share `CORRECTION_PROMPT_TOKENS`); only single-round calls (`chat`) use
  `context.input_budget` / `pack_budget`.
- Generalization: in any "retry carrying the previous output" loop (correction, follow-up, continuation), budget for the size of the **last** round.

## Locks
- Lock: tests/test_context.py::test_budgets_follow_the_window_the_caller_passes_in
- Mutation: `run-budget-ignores-the-correction-round`

## Source
- agent-dev-harness knowledge card `bounded-correction-round-needs-its-own-context-budget` (verified 2026-10-21)
- agent-dev-harness `docs/design/localllm.md` §8 "pitfalls of the first version"
