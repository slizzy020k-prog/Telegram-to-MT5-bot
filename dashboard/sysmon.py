"""Cheap process and memory readings with the standard library. None when a reading is unavailable."""

from __future__ import annotations

import os
import sys
import time
from typing import Optional, Tuple


class CpuMeter:
    def __init__(self):
        self._at, self._used = time.monotonic(), self._spent()
        self.percent: Optional[float] = None

    @staticmethod
    def _spent() -> float:
        spent = os.times()
        return spent.user + spent.system

    def sample(self) -> Optional[float]:
        """Share of the whole machine used by this process since the last sample (at least 2 s apart)."""
        now = time.monotonic()
        if now - self._at >= 2:
            used = self._spent()
            self.percent = 100.0 * (used - self._used) / (now - self._at) / (os.cpu_count() or 1)
            self._at, self._used = now, used
        return self.percent


def durations(events) -> Tuple[Optional[float], Optional[float]]:
    """(signal to first order request, request to broker answer) in seconds, averaged, from the audit trail."""
    processing, execution = [], []
    signal_at = request_at = None
    for event in events[-2000:]:
        kind = event.get("kind")
        if kind == "signal_received":
            signal_at = event["at"]
        elif kind == "order_request":
            request_at = event["at"]
            if signal_at is not None and 0 <= request_at - signal_at < 30:
                processing.append(request_at - signal_at)
            signal_at = None
        elif kind == "broker_response" and request_at is not None:
            execution.append(event["at"] - request_at)
            request_at = None
    mean = lambda values: sum(values) / len(values) if values else None
    return mean(processing), mean(execution)


def memory() -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """(application MB, system used GB, system total GB)."""
    try:
        if sys.platform == "win32":
            return _windows_memory()
        with open("/proc/self/status", encoding="ascii") as handle:
            own = next(int(l.split()[1]) for l in handle if l.startswith("VmRSS:")) / 1024
        with open("/proc/meminfo", encoding="ascii") as handle:
            info = {l.split(":")[0]: int(l.split()[1]) for l in handle}
        total = info["MemTotal"] / 1048576
        return own, total - info["MemAvailable"] / 1048576, total
    except Exception:
        return None, None, None


def _windows_memory():
    import ctypes
    from ctypes import wintypes

    class Status(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
            (n, ctypes.c_ulonglong) for n in
            ("total", "available", "total_page", "free_page", "total_virtual", "free_virtual", "extended")]

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (n, ctypes.c_size_t) for n in
            ("peak_working", "working", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "pagefile",
             "peak_pagefile")]

    status = Status()
    status.length = ctypes.sizeof(status)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    query = ctypes.windll.psapi.GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    own = counters.working / 1048576 if query(kernel.GetCurrentProcess(), ctypes.byref(counters),
                                              counters.cb) else None
    total = status.total / 1073741824
    return own, total - status.available / 1073741824, total
