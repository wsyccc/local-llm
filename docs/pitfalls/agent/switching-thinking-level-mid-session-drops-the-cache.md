# Switching the thinking level mid-session invalidates the whole prefix cache

Also in: models

## Symptom (2026-10-22, replaying a real session)
Same request, off → low (xhigh likewise): all 13.8K tokens recomputed, 34 s; off → medium only falls back to the latest 2048-aligned checkpoint (about 4 s of recompute).

## Root cause
The Qwen3.8 template puts the level instruction at the **very start** of the system block (present for low / xhigh, absent for medium / off) ⇒ switching levels changes content near the first token, so the entire prefix after it no longer matches.

## Rule
- One level for a whole agent session: the Pi relay pins the thinking fields of every request to this run's level, whatever Pi itself sent
  (`src/local_llm/agent/pi/relay.py::Relay._forward` → `rewrite_body`; the level is set by `Relay(thinking=…)` and ⛔ never changes mid-session).
- To switch levels, start a new session.

## Locks
- Lock: tests/test_relay.py::test_thinking_fields_written_top_level_and_max_tokens_capped — Pi sends high, upstream receives this run's medium
- Lock: tests/test_relay.py::test_rewrite_body_pure

## Source
- agent-dev-harness `docs/design/qwen-agent-eval.md` §5.3 (level-switch row)
- agent-dev-harness knowledge card `mlx-vlm-thinking-switch-is-a-top-level-field` (verified 2026-10-22), "level instruction at the start of the system block"
