# -*- coding: utf-8 -*-
"""Shared fixtures for the full suite.

- `src/` inserted into sys.path (test files also insert it themselves: test files are self-sufficient).
- **Network seal**: the test process may only connect to loopback (127.0.0.0/8, ::1) and unix sockets; anything else raises `OSError` on the spot (⛔ tests never touch real services --
  the host proxy is on the LAN, and one test with a wrong address would push requests into the real engine). Criterion `outbound_allowed` (pure function), locked by tests/test_conftest_seal.py.
- `LOCAL_LLM_DEPLOY` is always removed from env during tests (⛔ tests must never read the host's deploy config).
"""
from __future__ import annotations

import ipaddress
import os
import socket
import sys

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
TESTS = os.path.dirname(os.path.abspath(__file__))
for p in (SRC, TESTS):
    if p not in sys.path:
        sys.path.insert(0, p)


def outbound_allowed(family: int, address) -> bool:
    """May the test process connect to this address (pure function): unix socket / loopback -> yes; everything else -> no."""
    if family == getattr(socket, "AF_UNIX", None):
        return True
    host = address[0] if isinstance(address, tuple) and address else address
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex


def _sealed_connect(self, address):
    if not outbound_allowed(self.family, address):
        raise OSError("test network seal: connecting to %r is not allowed (loopback only)" % (address,))
    return _real_connect(self, address)


def _sealed_connect_ex(self, address):
    if not outbound_allowed(self.family, address):
        raise OSError("test network seal: connecting to %r is not allowed (loopback only)" % (address,))
    return _real_connect_ex(self, address)


@pytest.fixture(autouse=True)
def _outbound_seal(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _sealed_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _sealed_connect_ex)
    monkeypatch.delenv("LOCAL_LLM_DEPLOY", raising=False)
    yield
