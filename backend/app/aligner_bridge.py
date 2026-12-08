"""独立 Python 3.11 对齐 worker 的本机桥接层。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

WORKER_SCRIPT = Path(
    os.getenv(
        "KARAOKE_ALIGNER_WORKER",
        str(Path(__file__).resolve().parents[2] / "aligner" / "align_worker.py"),
    )
)
_CANDIDATE_PATHS = (
    str(Path.home() / "AppData" / "Local" / "Programs" / "Python" / "Python311" / "python.exe"),
    r"C:\Users\Administrator\AppData\Local\Programs\Python\Python311\python.exe",
    r"C:\Python311\python.exe",
)


def _is_windows() -> bool:
    return os.name == "nt"


def _probe_py_launcher() -> str | None:
    """Windows 下通过 py launcher 探测 3.11 解释器路径；失败返回 None。"""
    if not _is_windows():
        return None
    try:
        process = subprocess.run(
            ["py", "-3.11", "-c", "import sys;print(sys.executable)"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if process.returncode != 0:
        return None
    executable = process.stdout.strip().strip('"').strip()
    return executable or None


def _registry_pythons() -> list[str]:
    """Windows 注册表里登记过的 Python 3.11 安装路径；非 Windows 返回空列表。"""
    if not _is_windows():
        return []
    try:
        import winreg
    except ImportError:
        return []
    results: list[str] = []
    subkey = r"SOFTWARE\Python\PythonCore\3.11\InstallPath"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ | view) as key:
                    value, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            if value:
                results.append(str(Path(str(value)) / "python.exe"))
    return results


def _candidates() -> list[str]:
    values: list[str] = []
    configured = os.getenv("KARAOKE_ALIGNER_PYTHON", "").strip()
    if configured:
        values.append(configured)
    values.extend(_CANDIDATE_PATHS)
    for name in ("python3.11", "python"):
        discovered = shutil.which(name)
        if discovered:
            values.append(discovered)
    launcher = _probe_py_launcher()
    if launcher:
        values.append(launcher)
    values.extend(_registry_pythons())
    return list(dict.fromkeys(value for value in values if value))


@lru_cache(maxsize=1)
def find_aligner_python() -> str | None:
    """只接受 Python 3.11 且三类依赖均可导入的解释器，不自动安装依赖。"""
    if not WORKER_SCRIPT.is_file():
        return None
    probe_code = (
        "import sys; assert sys.version_info[:2] == (3, 11); "
        "import torch, demucs, faster_whisper"
    )
    for candidate in _candidates():
        if not Path(candidate).is_file() and shutil.which(candidate) is None:
            continue
        try:
            process = subprocess.run(
                [candidate, "-c", probe_code],
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if process.returncode == 0:
            return candidate
    return None


_CUDA_CACHE: dict[str, bool] = {}
_CUDA_LOCK = threading.Lock()


def cuda_available() -> bool:
    """在对齐解释器中检测 CUDA；按解释器路径缓存，避免重复导入 torch。"""
    interpreter = find_aligner_python()
    if interpreter is None:
        return False
    with _CUDA_LOCK:
        if interpreter in _CUDA_CACHE:
            return _CUDA_CACHE[interpreter]
    try:
        process = subprocess.run(
            [interpreter, "-c", "import torch; print(1 if torch.cuda.is_available() else 0)"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        available = process.returncode == 0 and process.stdout.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        available = False
    with _CUDA_LOCK:
        _CUDA_CACHE[interpreter] = available
    return available


def clear_cuda_cache() -> None:
    with _CUDA_LOCK:
        _CUDA_CACHE.clear()


def _log_tail(log_path: Path, count: int = 12) -> str:
    try:
        return "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-count:])
    except OSError:
        return ""


_PROCESS_LOCK = threading.Lock()
_PROCESS: subprocess.Popen | None = None


def _terminate_process(process: subprocess.Popen) -> None:
    """结束对齐 worker；Windows 上优先结束整棵子进程树（python/demucs/torch）。"""
    if process.poll() is not None:
        return
    if os.name == "nt" and getattr(process, "pid", None):
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        process.terminate()
        process.wait(timeout=5)
        return
    except (subprocess.TimeoutExpired, OSError):
        pass
    try:
        process.kill()
        process.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


def terminate_running_aligner() -> None:
    """终止当前正在运行的对齐子进程（供服务关闭时调用）。"""
    with _PROCESS_LOCK:
        process = _PROCESS
    if process is not None:
        _terminate_process(process)


def run_aligner(
    audio_path: str | Path,
    lyrics_text: str,
    vocals_out: str | Path,
    *,
    cache_dir: str | Path,
    log_path: str | Path,
    model: str | None = None,
    timeout: float | None = None,
    device: str = "cpu",
    language: str | None = None,
) -> dict[str, Any]:
    """同步调用 worker；调用方负责在线程中排队，失败时保留真实异常。"""
    global _PROCESS
    interpreter = find_aligner_python()
    if interpreter is None:
        raise RuntimeError("未找到可用的 Python 3.11 对齐环境（需 torch、demucs、faster-whisper）")
    if device == "cuda" and not cuda_available():
        raise RuntimeError("当前环境未检测到可用 CUDA，请切换到 CPU 模式后重试")
    # GTX 10 系等算力 < 7.0 的 GPU 不支持高效 fp16，int8_float32 兼容性最好
    compute_type = "int8_float32" if device == "cuda" else "int8"
    audio = Path(audio_path).expanduser().resolve()
    if not audio.is_file():
        raise RuntimeError(f"待对齐音频不存在：{audio}")
    cache = Path(cache_dir).expanduser().resolve()
    cache.mkdir(parents=True, exist_ok=True)
    log_target = Path(log_path).expanduser().resolve()
    log_target.parent.mkdir(parents=True, exist_ok=True)
    selected_model = model or os.getenv("KARAOKE_ALIGNER_MODEL", "small").strip() or "small"
    timeout_seconds = timeout or float(os.getenv("KARAOKE_ALIGNER_TIMEOUT_SECONDS", "3600"))

    with tempfile.TemporaryDirectory(prefix="karaoke_align_") as temporary_directory:
        temporary = Path(temporary_directory)
        lyrics_file = temporary / "lyrics.txt"
        words_file = temporary / "words.json"
        lyrics_file.write_text(lyrics_text, encoding="utf-8")
        command = [
            interpreter,
            str(WORKER_SCRIPT),
            "--audio",
            str(audio),
            "--lyrics",
            str(lyrics_file),
            "--vocals-out",
            str(Path(vocals_out).expanduser().resolve()),
            "--words-out",
            str(words_file),
            "--model",
            selected_model,
            "--device",
            device,
            "--compute-type",
            compute_type,
            "--reuse-vocals",
        ]
        if language:
            command.extend(["--language", language])
        environment = os.environ.copy()
        environment["HF_HOME"] = str(cache / "hf")
        environment["TORCH_HOME"] = str(cache / "torch")
        environment["PYTHONIOENCODING"] = "utf-8"
        # 国内镜像优先：KARAOKE_HF_ENDPOINT 需在白名单内，非法值回退默认镜像
        from app.alignment_setup import _safe_hf_endpoint  # 延迟导入避免循环依赖

        environment["HF_ENDPOINT"] = _safe_hf_endpoint()
        # Xet CDN 在部分国内网络不可达，禁用后走普通 HTTP 下载
        environment["HF_HUB_DISABLE_XET"] = "1"
        environment.setdefault("HF_HUB_ETAG_TIMEOUT", "15")
        environment.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
        with log_target.open("w", encoding="utf-8") as log:
            label = "CUDA" if device == "cuda" else "CPU"
            log.write(f"本地歌词后处理：{label} / {compute_type}\n")
            log.write(" ".join(command) + "\n")
            log.flush()
            process = subprocess.Popen(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=environment,
            )
            with _PROCESS_LOCK:
                _PROCESS = process
            try:
                returncode = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                _terminate_process(process)
                raise RuntimeError(f"歌词对齐超时，详见日志 {log_target}") from exc
            finally:
                with _PROCESS_LOCK:
                    if _PROCESS is process:
                        _PROCESS = None
        if returncode != 0 or not words_file.is_file():
            tail = _log_tail(log_target)
            raise RuntimeError(f"对齐 worker 失败（退出码 {process.returncode}）：{tail}")
        try:
            payload = json.loads(words_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"对齐 worker 返回了无效结果：{exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("words"), list):
        raise RuntimeError("对齐 worker 结果缺少 words")
    return payload
