# -*- coding: utf-8 -*-
"""Lock for the network seal itself. Name the Break: `outbound_allowed` allows a non-loopback address (or the seal is not hooked up) -> red here."""
from __future__ import annotations

import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import conftest  # noqa: E402


def test_only_loopback_is_allowed():
    assert conftest.outbound_allowed(socket.AF_INET, ("127.0.0.1", 80))
    assert conftest.outbound_allowed(socket.AF_INET6, ("::1", 80, 0, 0))
    assert not conftest.outbound_allowed(socket.AF_INET, ("10.0.0.9", 18080))
    assert not conftest.outbound_allowed(socket.AF_INET, ("example.com", 443))


def test_the_seal_is_live_in_every_test():
    s = socket.socket()
    try:
        with pytest.raises(OSError, match="network seal"):
            s.connect(("10.0.0.9", 18080))
    finally:
        s.close()
