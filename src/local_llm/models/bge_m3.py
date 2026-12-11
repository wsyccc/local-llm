# -*- coding: utf-8 -*-
"""Model profile for BAAI/bge-m3 (the runner-up in the A/B; kept so the A/B can be reproduced)."""
from __future__ import annotations

from local_llm.models import EmbedModel

MODEL = EmbedModel(
    "bge-m3", "BAAI/bge-m3", "5617a9f61b028005" "a4858fdac845db40" "6aefb181",
    "models/bge-m3", 1024, False, "", "", peak_gb=3.9,
    why="Alternative candidate (lost the A/B): XLM-R large, dense + sparse, 8K; only dense is used here; CLS pooling, "
        "no dimension truncation. peak_gb = phys_footprint of a standalone Encoder after full-load encoding "
        "(3,867MB; never measured through the worker)")
