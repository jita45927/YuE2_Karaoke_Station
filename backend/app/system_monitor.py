"""本机资源占用采集：CPU、内存、显存，供界面状态条展示。

只使用标准库：Windows 下通过 kernel32 读取系统时间与内存状态，
显存复用 gpu 模块的 nvidia-smi 查询。读取失败时返回 None，由界面显示 "--"。
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from ctypes import wintypes

from app.gpu import nvidia_memory_usage

logger = logging.getLogger(__name__)

# 显存查询要启动子进程，结果缓存一小段时间，避免每轮轮询都拉进程
_VRAM_TTL_SECONDS = 2.0


class _FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


_cpu_lock = threading.Lock()
_last_cpu_ticks: tuple[int, int] | None = None
_vram_lock = threading.Lock()
_vram_cache: tuple[float, dict | None] | None = None


def _supported() -> bool:
    return os.name == "nt"


def _ticks(value: _FileTime) -> int:
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _read_cpu_ticks() -> tuple[int, int] | None:
    """返回 (空闲 tick, 总 tick)；GetSystemTimes 的内核时间已包含空闲时间。"""
    if not _supported():
        return None
    idle = _FileTime()
    kernel = _FileTime()
    user = _FileTime()
    try:
        ok = ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        )
    except (AttributeError, OSError):
        return None
    if not ok:
        return None
    return _ticks(idle), _ticks(kernel) + _ticks(user)


def cpu_percent() -> float | None:
    """两次采样之间的平均 CPU 占用率；首次调用没有基准，返回 None。"""
    global _last_cpu_ticks
    current = _read_cpu_ticks()
    if current is None:
        return None
    with _cpu_lock:
        previous = _last_cpu_ticks
        _last_cpu_ticks = current
    if previous is None:
        return None
    idle_delta = current[0] - previous[0]
    total_delta = current[1] - previous[1]
    if total_delta <= 0:
        return None
    percent = (1 - idle_delta / total_delta) * 100
    return round(min(100.0, max(0.0, percent)), 1)


def memory_usage() -> dict | None:
    if not _supported():
        return None
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    try:
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    except (AttributeError, OSError):
        return None
    if not ok:
        return None
    total_mib = status.ullTotalPhys // (1024 * 1024)
    used_mib = (status.ullTotalPhys - status.ullAvailPhys) // (1024 * 1024)
    return {
        "percent": float(status.dwMemoryLoad),
        "used_mib": used_mib,
        "total_mib": total_mib,
    }


def vram_usage() -> dict | None:
    global _vram_cache
    cached = _vram_cache
    if cached is not None and time.monotonic() - cached[0] < _VRAM_TTL_SECONDS:
        return cached[1]
    with _vram_lock:
        cached = _vram_cache
        if cached is not None and time.monotonic() - cached[0] < _VRAM_TTL_SECONDS:
            return cached[1]
        result: dict | None = None
        usage = nvidia_memory_usage()
        if usage is not None:
            used_mib, total_mib = usage
            result = {
                "percent": round(min(100.0, used_mib / total_mib * 100), 1),
                "used_mib": used_mib,
                "total_mib": total_mib,
            }
        _vram_cache = (time.monotonic(), result)
        return result


def system_stats() -> dict:
    """一次性返回三项占用；CPU 首次采样时短暂等待，避免首屏显示空值。"""
    cpu = cpu_percent()
    if cpu is None:
        time.sleep(0.12)
        cpu = cpu_percent()
    return {
        "cpu": {"percent": cpu},
        "memory": memory_usage(),
        "vram": vram_usage(),
    }
