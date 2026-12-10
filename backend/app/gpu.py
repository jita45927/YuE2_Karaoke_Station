"""本机显卡探测：判断是否满足本地 YuE2 生成的显存要求。

判定顺序：nvidia-smi（最可靠）→ 注册表 qwMemorySize（覆盖 AMD/Intel 独显）
→ WMI AdapterRAM（最后兜底）。静态读不到时返回 supported=None，由调用方
在引擎加载完成后再复核一次实时容量。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)

MIN_LOCAL_VRAM_MIB = 6 * 1024
RESIDENT_VRAM_MIB = 8 * 1024
# 虚拟显卡 / 远程桌面 / 串流显卡，不参与判定
_VIRTUAL_KEYWORDS = (
    "basic display",
    "remote",
    "virtual",
    "parsec",
    "citrix",
    "vmware",
    "virtualbox",
    "hyper-v",
    "displaylink",
    "todesk",
    "sunlogin",
    "oray",
    "gameviewer",
    "meta ",
)


@dataclass(frozen=True)
class GpuProbe:
    supported: bool | None
    name: str | None
    total_mib: int | None
    source: str
    reason: str
    # 显存 ≥ 8 GB 才允许常驻；读不到容量时为 None（按允许处理）
    resident_allowed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_lock = threading.Lock()
_cached: GpuProbe | None = None


def _is_virtual(name: str) -> bool:
    lowered = name.strip().lower()
    return any(keyword in lowered for keyword in _VIRTUAL_KEYWORDS)


def _is_integrated(name: str) -> bool:
    """按名称判断是否为核显；仅用于没有可读显存容量的适配器。"""
    lowered = name.strip().lower()
    if "intel" in lowered:
        if "arc" in lowered:
            # Arc 独显带型号（A770/B580）；Core Ultra 核显名为 Arc(TM) Graphics
            return re.search(r"\b[a-z]\d{3}\b", lowered) is None
        return "graphics" in lowered
    if "amd" in lowered and "radeon" in lowered:
        # RX / Pro / FirePro / VII 为独显，其余 Radeon（含 Vega、780M 等核显）按核显处理
        return re.search(r"\b(rx|pro|firepro|vii)\b", lowered) is None
    return "qualcomm" in lowered or "adreno" in lowered


def _dedicated_adapters(adapters: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """去掉没有独立显存的核显；容量可读的适配器保留，交由容量判定。"""
    return [(name, memory) for name, memory in adapters if memory > 0 or not _is_integrated(name)]


def parse_nvidia_smi(text: str) -> tuple[str, int] | None:
    """解析 `nvidia-smi --query-gpu=name,memory.total` 的输出，取显存最大的一块。"""
    best: tuple[str, int] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.rsplit(",", 1)]
        if len(parts) != 2:
            continue
        name, value = parts
        try:
            total = int(float(value))
        except ValueError:
            continue
        if total <= 0:
            continue
        if best is None or total > best[1]:
            best = (name, total)
    return best


def _nvidia_smi_candidates() -> list[str]:
    candidates = []
    found = shutil.which("nvidia-smi")
    if found:
        candidates.append(found)
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidates.append(os.path.join(system_root, "System32", "nvidia-smi.exe"))
    candidates.append(
        os.path.join(
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            "NVIDIA Corporation",
            "NVSMI",
            "nvidia-smi.exe",
        )
    )
    return candidates


def _query_nvidia_smi() -> tuple[str, int] | None:
    for executable in _nvidia_smi_candidates():
        if not os.path.isfile(executable):
            continue
        try:
            result = subprocess.run(
                [
                    executable,
                    "--query-gpu=name,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        parsed = parse_nvidia_smi(result.stdout)
        if parsed is not None:
            return parsed
    return None


def nvidia_memory_usage() -> tuple[int, int] | None:
    """读取当前显存占用：返回 (已用 MiB, 总 MiB)；无 NVIDIA 显卡或读取失败为 None。"""
    for executable in _nvidia_smi_candidates():
        if not os.path.isfile(executable):
            continue
        try:
            result = subprocess.run(
                [
                    executable,
                    "--query-gpu=memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        best: tuple[int, int] | None = None
        for raw in result.stdout.splitlines():
            parts = [part.strip() for part in raw.split(",")]
            if len(parts) != 2:
                continue
            try:
                used, total = int(float(parts[0])), int(float(parts[1]))
            except ValueError:
                continue
            if total <= 0 or used < 0:
                continue
            # 多卡时取显存最大的一块，与容量探测保持一致
            if best is None or total > best[1]:
                best = (min(used, total), total)
        if best is not None:
            return best
    return None


def _registry_adapters() -> list[tuple[str, int]] | None:
    """读取注册表里的独显名称与显存（字节）。无法读取时返回 None。"""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    adapters: list[tuple[str, int]] = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
    except OSError:
        return None
    with root:
        index = 0
        while True:
            try:
                subkey = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            if not subkey.isdigit():
                continue
            try:
                with winreg.OpenKey(root, subkey) as key:
                    try:
                        name = str(winreg.QueryValueEx(key, "DriverDesc")[0])
                    except OSError:
                        continue
                    try:
                        with winreg.OpenKey(key, "HardwareInformation") as info:
                            memory = int(winreg.QueryValueEx(info, "qwMemorySize")[0])
                    except OSError:
                        memory = 0
            except OSError:
                continue
            if not name or _is_virtual(name):
                continue
            adapters.append((name, max(0, memory)))
    return adapters


def _wmi_adapters() -> list[tuple[str, int]] | None:
    """WMI 兜底；AdapterRAM 是 32 位字段，超过 4GB 会截断，截断值视为不可靠。"""
    if os.name != "nt":
        return None
    script = (
        "Get-CimInstance Win32_VideoController | "
        "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        return None
    adapters: list[tuple[str, int]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        if not name or _is_virtual(name):
            continue
        try:
            memory = int(item.get("AdapterRAM") or 0)
        except (TypeError, ValueError):
            memory = 0
        if memory >= (4 * 1024**3 - 1):
            # 32 位截断，无法据此判断真实容量
            memory = 0
        adapters.append((name, max(0, memory)))
    return adapters


def _judge(name: str | None, total_mib: int | None, source: str) -> GpuProbe:
    if total_mib is None or total_mib <= 0:
        return GpuProbe(
            supported=None,
            name=name or None,
            total_mib=None,
            source=source,
            reason="无法读取显卡显存的可靠容量，首次本地生成时会再复核",
            resident_allowed=None,
        )
    if total_mib < MIN_LOCAL_VRAM_MIB:
        return GpuProbe(
            supported=False,
            name=name,
            total_mib=total_mib,
            source=source,
            reason=(
                f"{name or '显卡'}显存约 {total_mib / 1024:.1f} GB，"
                f"低于本地生成所需的 6 GB；请改用云端 RunningHub"
            ),
            resident_allowed=False,
        )
    if total_mib >= RESIDENT_VRAM_MIB:
        return GpuProbe(
            supported=True,
            name=name,
            total_mib=total_mib,
            source=source,
            reason=f"检测到 {name or '独立显卡'}，显存约 {total_mib / 1024:.1f} GB",
            resident_allowed=True,
        )
    return GpuProbe(
        supported=True,
        name=name,
        total_mib=total_mib,
        source=source,
        reason=(
            f"检测到 {name or '独立显卡'}，显存约 {total_mib / 1024:.1f} GB，"
            "可本地生成，但不支持常驻显存"
        ),
        resident_allowed=False,
    )


def _probe_uncached() -> GpuProbe:
    nvidia = _query_nvidia_smi()
    if nvidia is not None:
        return _judge(nvidia[0], nvidia[1], "nvidia-smi")

    adapters = _registry_adapters()
    if adapters is not None:
        adapters = _dedicated_adapters(adapters)
    if adapters:
        name, memory = max(adapters, key=lambda item: item[1])
        return _judge(name, memory // (1024 * 1024) if memory else None, "registry")
    if adapters is not None:
        # 注册表可读，但没有可用独显
        return GpuProbe(
            False, None, None, "registry", "未检测到独立显卡，无法使用本地生成", False
        )

    wmi = _wmi_adapters()
    if wmi is not None:
        wmi = _dedicated_adapters(wmi)
    if wmi:
        name, memory = max(wmi, key=lambda item: item[1])
        return _judge(name, memory // (1024 * 1024) if memory else None, "wmi")
    if wmi is not None:
        return GpuProbe(
            False, None, None, "wmi", "未检测到独立显卡，无法使用本地生成", False
        )
    return GpuProbe(
        None, None, None, "unknown", "无法读取显卡信息，首次本地生成时会再复核", None
    )


def probe_gpu(refresh: bool = False) -> GpuProbe:
    """探测本机是否满足本地生成要求；结果缓存，refresh=True 时重新探测。"""
    global _cached
    with _lock:
        if _cached is None or refresh:
            _cached = _probe_uncached()
            logger.info(
                "显卡探测：supported=%s name=%s total=%s source=%s",
                _cached.supported,
                _cached.name,
                _cached.total_mib,
                _cached.source,
            )
        return _cached


def runtime_total_vram_mib() -> int | None:
    """引擎加载后复核容量：返回当前可读到的最大显存（MiB），读不到为 None。"""
    nvidia = _query_nvidia_smi()
    if nvidia is not None:
        return nvidia[1]
    adapters = _registry_adapters()
    if adapters is not None:
        adapters = _dedicated_adapters(adapters)
    if adapters:
        memory = max(adapters, key=lambda item: item[1])[1]
        return memory // (1024 * 1024) if memory else None
    wmi = _wmi_adapters()
    if wmi is not None:
        wmi = _dedicated_adapters(wmi)
    if wmi:
        memory = max(wmi, key=lambda item: item[1])[1]
        return memory // (1024 * 1024) if memory else None
    return None
