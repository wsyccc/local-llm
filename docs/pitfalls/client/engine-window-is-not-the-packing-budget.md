# The engine window is not the packing budget: enlarge the window and every caller that "fills it up" gets slower and times out together

Also in: models, deploy

## Symptom (2026-10-22, found when the context went from 32K to 64K)
If the budget for packing material is derived from the engine window, doubling the window silently doubles what a dozen callers pack:
- the drafting caller fills ≈ 58K tokens -> first-byte timeout (by the prefill floor) ≈ 310 s > its 240 s wall-clock budget => with more material it always times out and falls back to another model;
- a dependency-audit batch filled up -> two rounds ≈ 1300 s > the 720 s batch budget; prefill slows with length (14.6K at 391 tok/s -> 42.7K at 307 tok/s);
- background batches hold the only engine slot longer, so interactive callers starve more easily.
Likewise: a memory peak measured under one window, reused after the window changes = treating an unmeasured number as a measurement.

## Root cause
"Single source of truth + derivation" silently pushed a decision made for agent clients only (a larger window) onto every caller that derived its budget from it;
their wall-clock budgets / first-byte timeouts were all set for the old window.

## Rule
- "How long can the engine take" (hard limit: the client refuses to send beyond it, `client/context.py::input_budget`, window from the server capabilities) and
  "how full does a caller pack material" (`context.pack_budget(max_tokens, pack_window=…, window=…)`, the smaller of the two) are two separate settings;
  the packing window is chosen by the caller and does not follow the engine window.
- Before changing the window, grep every caller that "fills it up" (`pack_budget` / `run_input_budget` / `input_budget`) and check each wall-clock budget.
- Record the window a peak was measured at (`EngineProfile.peak_ctx`); if it differs from the current window -> `models.peak_problem` rejects it (health check DRIFT; the embedding "subtract resident" check cannot be decided).

## Locks
- Lock: tests/test_context.py::test_budgets_follow_the_window_the_caller_passes_in
- Lock: tests/test_models.py::test_peak_problem_only_accepts_a_peak_measured_at_the_current_window
- Lock: tests/test_deploycfg.py::test_problems_flags_a_peak_measured_under_another_window
- Lock: tests/test_embedgate.py::test_usable_mb_subtracts_the_resident_profiles_measured_peak
- Mutation: `pack-budget-follows-the-engine-window`

## Source
- agent-dev-harness knowledge card `engine-window-is-not-the-packing-budget` (verified 2026-10-22)
- agent-dev-harness `docs/design/qwen-agent-eval.md` §10.4 / §14 (cost of 64K and the decision)
