"""The app raises its own process priority to NORMAL at boot on Windows.

The restart task runs with Priority 7, so uvicorn inherited BELOW_NORMAL and starved for CPU
whenever the machine was busy (2026-10-30: /health 3-10 s, cycles 35-45 s instead of ~7 s).
Raising BELOW_NORMAL -> NORMAL needs no admin right, and doing it inside the app covers every
launch path (scheduled task, watchdog, manual)."""

from __future__ import annotations

import logging
import os

import pytest
from fastapi.testclient import TestClient

from app import main


class _FakeKernel32:
    def __init__(self, ok: bool = True, boom: bool = False):
        self.calls: list[tuple] = []
        self.ok = ok
        self.boom = boom

    def GetCurrentProcess(self):  # noqa: N802 - mirrors the Win32 name
        return 1234

    def SetPriorityClass(self, handle, cls):  # noqa: N802 - mirrors the Win32 name
        if self.boom:
            raise OSError("access denied")
        self.calls.append((handle, cls))
        return 1 if self.ok else 0


class _FakeWindll:
    def __init__(self, k32):
        self.kernel32 = k32


def test_sets_normal_priority_class_on_windows():
    k32 = _FakeKernel32()
    msg = main.raise_process_priority(os_name="nt", windll=_FakeWindll(k32))
    assert k32.calls == [(1234, 0x20)]  # NORMAL_PRIORITY_CLASS on this process
    assert "NORMAL" in msg


def test_noop_off_windows():
    k32 = _FakeKernel32()
    msg = main.raise_process_priority(os_name="posix", windll=_FakeWindll(k32))
    assert k32.calls == []
    assert "skipped" in msg


def test_failure_is_reported_never_raised():
    msg = main.raise_process_priority(os_name="nt", windll=_FakeWindll(_FakeKernel32(boom=True)))
    assert "failed" in msg
    msg = main.raise_process_priority(os_name="nt", windll=_FakeWindll(_FakeKernel32(ok=False)))
    assert "failed" in msg


def test_lifespan_raises_priority_and_still_boots(monkeypatch, caplog):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("must never break the boot")

    monkeypatch.setattr(main, "raise_process_priority", fake)
    with caplog.at_level(logging.WARNING), TestClient(main.app) as c:
        assert c.get("/health").status_code == 200
    assert len(calls) == 1


@pytest.mark.skipif(os.name != "nt", reason="Win32 API")
def test_real_call_reaches_normal_on_windows():
    """Exercise the REAL Win32 call: the fake-windll tests above could not catch untyped ctypes
    truncating the pseudo-handle (ERROR_INVALID_HANDLE on 64-bit), which is how the first
    version failed live. Drop this process to BELOW_NORMAL, then let the function raise it."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    k32.GetPriorityClass.restype = wintypes.DWORD
    me = k32.GetCurrentProcess()
    before = k32.GetPriorityClass(me)
    try:
        assert k32.SetPriorityClass(me, 0x4000)  # BELOW_NORMAL, like the scheduled task
        msg = main.raise_process_priority()
        assert msg == "process priority set to NORMAL", msg
        assert k32.GetPriorityClass(me) == 0x20
    finally:
        k32.SetPriorityClass(me, before)
