# -*- coding: utf-8 -*-
"""local_llm.agent -- two ways to let the model "use tools":

- **Python function tools** (a few functions the caller defines in its own process) -> `toolloop.run`: a simple tool loop in the library, through the proxy only, **not through Pi**;
- **Multi-step read / write / run commands** (needs a filesystem, a shell, long-session compaction) -> `pi`: start the pinned Pi (built-in tools + optional .ts extensions), connected to the proxy via a local relay.
- **Exact counts / sums / date differences / table statistics** -> `sandbox.python_tool`: a built-in tool for the tool loop; the model writes Python, which runs in an isolated sandbox and returns the result.
Design doc `docs/design/agent.md`.
"""
