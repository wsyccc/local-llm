# -*- coding: utf-8 -*-
"""Model profile for Qwen3-Embedding-0.6B (chosen in the 2026-10-21 A/B on friday; numbers and rationale in
`docs/models/qwen3-embedding-0.6b.md`)."""
from __future__ import annotations

from local_llm.models import EmbedModel

#: Query instruction (Qwen3-Embedding is instruction-aware: queries get "Instruct: <task>\nQuery:" prepended, documents
#: do not; the official recommendation is an English instruction).
#: Note: this instruction is about "retrieving engineering sessions" -- it is applied only for callers that declared
#: they may use `query` (deploy config `embed.input_types`); other callers that want instruction-aware queries prepend
#: their own `Instruct: ...\nQuery:` to the text.
QUERY_PROMPT = ("Instruct: Given a developer's question, ticket title or error description, retrieve passages "
                "from past engineering work sessions (owner and agent dialogue, tool calls) that discuss it\n"
                "Query:")

MODEL = EmbedModel(
    "qwen3-embedding-0.6b", "Qwen/Qwen3-Embedding-0.6B", "97b0c614be4d77ee" "51c0cef4e5f07c00" "f9eb65b3",
    "models/Qwen3-Embedding-0.6B", 1024, True, QUERY_PROMPT, "", peak_gb=4.2,
    why="A/B winner: Chinese + English + code, truncatable dimensions (MRL), instruction-aware; last-token pooling. "
        "peak_gb = measured phys_footprint_peak of the worker started through the proxy, 4,215MB (a standalone "
        "Encoder at full load is 3,759MB)")
