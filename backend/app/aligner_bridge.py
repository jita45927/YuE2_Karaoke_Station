"""独立 Python 3.11 对齐 worker 的本机桥接层。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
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


def _candidates() -> list[str]:
    values: list[str] = []
    configured = os.getenv("KARAOKE_ALIGNER_PYTHON", "").strip()
    if configured:
        values.append(configured)
    values.extend(_CANDIDATE_PATHS)
    discovered = shutil.which("python3.11")
    if discovered:
        values.append(discovered)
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


def _log_tail(log_path: Path, count: int = 12) -> str:
    try:
        return "\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-count:])
    except OSError:
        return ""


def run_aligner(
    audio_path: str | Path,
    lyrics_text: str,
    vocals_out: str | Path,
    *,
    cache_dir: str | Path,
    log_path: str | Path,
    model: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """同步调用 worker；调用方负责在线程中排队，失败时保留真实异常。"""
    interpreter = find_aligner_python()
    if interpreter is None:
        raise RuntimeError("未找到可用的 Python 3.11 对齐环境（需 torch、demucs、faster-whisper）")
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
            "cpu",
            "--compute-type",
            "int8",
            "--reuse-vocals",
        ]
        environment = os.environ.copy()
        environment["HF_HOME"] = str(cache / "hf")
        environment["TORCH_HOME"] = str(cache / "torch")
        environment["PYTHONIOENCODING"] = "utf-8"
        environment.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        environment.setdefault("HF_HUB_ETAG_TIMEOUT", "15")
        environment.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
        with log_target.open("w", encoding="utf-8") as log:
            log.write("本地歌词后处理：CPU / int8\n")
            log.write(" ".join(command) + "\n")
            log.flush()
            try:
                process = subprocess.run(
                    command,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=timeout_seconds,
                    env=environment,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"歌词对齐超时，详见日志 {log_target}") from exc
        if process.returncode != 0 or not words_file.is_file():
            tail = _log_tail(log_target)
            raise RuntimeError(f"对齐 worker 失败（退出码 {process.returncode}）：{tail}")
        try:
            payload = json.loads(words_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"对齐 worker 返回了无效结果：{exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("words"), list):
        raise RuntimeError("对齐 worker 结果缺少 words")
    return payload
