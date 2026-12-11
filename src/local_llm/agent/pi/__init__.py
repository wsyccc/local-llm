# -*- coding: utf-8 -*-
"""local_llm.agent.pi -- run multi-step tasks through Pi (a local agent client: built-in read / bash / edit / write tools + optional .ts extensions).

Why Pi (reuse a mature client instead of building a generic agent): measured 2026-10-22 (`docs/design/agent.md`, tool selection) Pi 1.4.0 against local Qwen
had a 1.9K-token first-turn input, ~5s cold time-to-first-token and 47s for an image task, so Pi was adopted. This package only **installs, configures and supervises** it:
- `install`: pinned install / self-heal (npm, into the user directory; never global, never touches PATH);
- `config`: renders this round's `models.json` / `settings.json` (context window and thinking levels read from server capabilities, never hard-coded);
- `relay`: the local relay (Pi <-> proxy): Pi only gets a one-time token, the real key stays in the Python process; priority / thinking level pinned; a budget per case; logs metadata, not content;
- `runner`: builds argv / env, runs one session and stops it on wall clock / external cancel / "time to stop" (whole process group);
- `session`: the above steps end to end (`run_once`, CLI `local-llm pi run`);
- `loop` + `guard` + `guard_ext.ts`: the device-tier tool loop (a tool whitelist per call, cwd + add_dirs directory fence, output limits; criteria in Python).
The agent loop itself belongs to Pi; which tools, which extensions and the system prompt are up to the caller.
"""
