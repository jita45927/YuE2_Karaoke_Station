"""应用私有歌词对齐环境的串行准备与内存状态。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any

from app.aligner_bridge import WORKER_SCRIPT, clear_cuda_cache, find_aligner_python

logger = logging.getLogger(__name__)

PYTHON_VERSION = "3.11.9"
PYTHON_URLS = (
    f"https://mirrors.huaweicloud.com/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-amd64.exe",
    f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-amd64.exe",
)
PYPI_URLS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://pypi.org/simple",
)
# Windows 的 PyPI 版 torch 即 CPU 构建，可直接从国内 PyPI 镜像安装，
# 避免官方 PyTorch 索引把依赖指向 files.pythonhosted.org 导致超时
TORCH_URLS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://pypi.org/simple",
)
HF_ENDPOINTS = (
    "https://hf-mirror.com",
    "https://huggingface.co",
)
ALLOWED_HF_ENDPOINTS = (
    "https://www.modelscope.cn",
    "https://hf-mirror.com",
    "https://huggingface.co",
)
WHISPER_REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json")
WHISPER_MODELS = {
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
}
# 国内 ModelScope 镜像优先；HF 镜像与官方站仅作回退
MODELSCOPE_ENDPOINT = "https://modelscope.cn/api/v1/models"
MODELSCOPE_MODELS = {
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
}
_DETAIL_LIMIT = 500
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|authorization|signature|sig)=([^\s&]+)"
)
_BEARER = re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s]+")
_PERCENT = re.compile(r"(\d{1,3})(?:\.\d+)?%")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_hf_endpoint(value: str | None = None) -> str:
    """只接受白名单内的 HuggingFace 端点，其余回退到项目默认镜像。"""
    candidate = (value if value is not None else os.getenv("KARAOKE_HF_ENDPOINT", "")).strip()
    candidate = candidate.rstrip("/")
    if not candidate:
        return HF_ENDPOINTS[0]
    if candidate in ALLOWED_HF_ENDPOINTS:
        return candidate
    logger.warning("忽略不在白名单内的 HF_ENDPOINT，已回退到默认镜像 %s", HF_ENDPOINTS[0])
    return HF_ENDPOINTS[0]


def _sanitize(value: Any) -> str:
    text = " ".join(str(value or "").split())
    home = str(Path.home())
    if home:
        text = text.replace(home, "~")
    for name in (
        "RUNNINGHUB_API_KEY",
        "KARAOKE_RUNNINGHUB_API_KEY",
        "LLM_API_KEY",
        "KARAOKE_LLM_API_KEY",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
    ):
        secret = os.getenv(name, "")
        if len(secret) >= 4:
            text = text.replace(secret, "***")
    text = _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}=***", text)
    text = _BEARER.sub(lambda match: f"{match.group(1)}***", text)
    if len(text) > _DETAIL_LIMIT:
        text = text[: _DETAIL_LIMIT - 3] + "..."
    return text


class SetupStopped(Exception):
    pass


class SetupError(RuntimeError):
    pass


class AlignmentSetupService:
    def __init__(
        self,
        data_dir: Path,
        model_size_provider: Callable[[], str] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.runtime_dir = self.data_dir / "runtime"
        self._model_size_provider = model_size_provider
        self._model_size = model_size_provider() if model_size_provider else "small"
        # 准备过程中用户又切换了模型时先登记，由当前 worker 完成后继续下载
        self._pending_model: str | None = None
        self.log_path = self.data_dir / "logs" / "alignment-setup.log"
        self._lock = threading.RLock()
        self._process_lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._closed = False
        self._state: dict[str, Any] = {
            "status": "idle",
            "phase": "idle",
            "message": "歌词对齐环境尚未开始准备",
            "detail": None,
            "percent": None,
            "error": None,
            "updated_at": None,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def is_ready(self) -> bool:
        with self._lock:
            return self._state["status"] == "ready"

    def _update(
        self,
        phase: str,
        message: str,
        *,
        detail: str | None = None,
        percent: float | None = None,
        error: str | None = None,
    ) -> None:
        status = "ready" if phase == "ready" else "error" if phase == "error" else "running"
        with self._lock:
            self._state = {
                "status": status,
                "phase": phase,
                "message": message,
                "detail": _sanitize(detail) if detail else None,
                "percent": percent,
                "error": _sanitize(error) if error else None,
                "updated_at": _utc_now(),
            }

    def _detail(self, value: str) -> None:
        with self._lock:
            self._state["detail"] = _sanitize(value) if value else None
            self._state["updated_at"] = _utc_now()

    def _write_log(self, message: str) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as log:
                log.write(f"[{_utc_now()}] {_sanitize(message)}\n")
        except OSError:
            pass

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._closed or self._state["status"] in {"running", "ready"}:
                return dict(self._state)
            if self._thread is not None and self._thread.is_alive():
                return dict(self._state)
            if self._state["status"] == "error":
                return dict(self._state)
            return self._launch_locked()

    def retry(self) -> dict[str, Any]:
        with self._lock:
            if self._closed or self._state["status"] in {"running", "ready"}:
                return dict(self._state)
            if self._thread is not None and self._thread.is_alive():
                return dict(self._state)
            return self._launch_locked()

    @property
    def model_dir(self) -> Path:
        return self.data_dir / "models" / f"faster-whisper-{self._model_size}"

    def _whisper_ready(self, size: str | None = None) -> bool:
        directory = self.data_dir / "models" / f"faster-whisper-{size or self._model_size}"
        return all((directory / name).is_file() for name in WHISPER_REQUIRED_FILES) and any(
            (directory / name).is_file() for name in ("vocabulary.txt", "vocabulary.json")
        )

    def selected_model_ready(self) -> bool:
        """当前设置选中的模型是否完整落盘；切换模型后对齐队列据此等待下载。"""
        with self._lock:
            size = (
                self._model_size_provider()
                if self._model_size_provider is not None
                else self._model_size
            )
            return self._whisper_ready(size)

    def prepare_model(self, size: str) -> dict[str, Any]:
        """切换到指定模型并只下载该模型；未选中的模型不会提前下载。"""
        if size not in WHISPER_MODELS:
            return dict(self._state)
        with self._lock:
            if self._closed:
                return dict(self._state)
            if self._state["status"] == "running":
                # 当前 worker 正在准备别的模型，登记后由它完成后继续下载所选模型
                self._pending_model = size
                return dict(self._state)
            if size == self._model_size and self._whisper_ready():
                return dict(self._state)
            self._model_size = size
            self._stop.clear()
            self._update(
                "downloading_whisper", f"正在准备 faster-whisper-{size} 模型"
            )
            self._thread = threading.Thread(
                target=self._worker,
                kwargs={"model_only": True},
                name="alignment-model",
                daemon=True,
            )
            self._thread.start()
            return dict(self._state)

    def _launch_locked(self) -> dict[str, Any]:
        self._stop.clear()
        self._update("checking", "正在检查 Python 3.11 与歌词对齐依赖")
        self._thread = threading.Thread(
            target=self._worker,
            name="alignment-setup",
            daemon=True,
        )
        self._thread.start()
        return dict(self._state)

    def _worker(self, model_only: bool = False) -> None:
        try:
            while True:
                with self._lock:
                    pending = self._pending_model
                    self._pending_model = None
                if pending is not None:
                    model_only = True
                if self._model_size_provider is not None:
                    self._model_size = self._model_size_provider()
                interpreter = self._prepare_python()
                if model_only:
                    self._download_whisper_model(interpreter)
                else:
                    self._prepare_models(interpreter)
                self._validate_environment(interpreter)
                os.environ["KARAOKE_ALIGNER_PYTHON"] = interpreter
                find_aligner_python.cache_clear()
                clear_cuda_cache()
                self._write_log(f"歌词对齐环境已就绪：{interpreter}")
                self._update("ready", "歌词对齐环境已就绪")
                # 就绪瞬间又收到模型切换请求时继续准备，不能报告就绪后放着不管
                with self._lock:
                    if self._pending_model is None:
                        break
        except SetupStopped:
            self._write_log("歌词对齐环境准备已停止")
        except Exception as exc:
            message = _sanitize(str(exc) or exc.__class__.__name__)
            self._write_log(f"准备失败：{message}")
            with self._lock:
                detail = self._state.get("detail")
            self._update(
                "error",
                "歌词对齐环境准备失败，可重试",
                detail=detail,
                error=message,
            )

    @property
    def _python_dir(self) -> Path:
        return self.runtime_dir / f"python-{PYTHON_VERSION}"

    @property
    def _venv_dir(self) -> Path:
        return self.runtime_dir / "venv"

    @property
    def _venv_python(self) -> Path:
        return self._venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def _probe(self, interpreter: Path, *, dependencies: bool) -> bool:
        code = "import sys; assert sys.version_info[:2] == (3, 11)"
        if dependencies:
            code += "; import torch, torchaudio, demucs, faster_whisper, huggingface_hub"
        try:
            return self._run([str(interpreter), "-c", code], check=False) == 0
        except (OSError, SetupError):
            return False

    def _prepare_python(self) -> str:
        existing = find_aligner_python()
        if existing and self._probe(Path(existing), dependencies=True):
            self._write_log(f"复用已验证的解释器：{existing}")
            return existing
        if self._stop.is_set():
            raise SetupStopped()
        if self._venv_python.is_file() and self._probe(self._venv_python, dependencies=True):
            self._write_log(f"复用应用私有环境：{self._venv_python}")
            return str(self._venv_python)

        if os.name != "nt":
            raise SetupError("未找到可用的 Python 3.11；自动安装目前仅支持 Windows")
        private_python = self._python_dir / "python.exe"
        if not private_python.is_file() or not self._probe(private_python, dependencies=False):
            self._install_python(private_python)

        self._update("creating_environment", "正在创建应用私有 Python 环境")
        if self._venv_dir.exists():
            shutil.rmtree(self._venv_dir)
        self._run([str(private_python), "-m", "venv", str(self._venv_dir)])
        interpreter = str(self._venv_python)
        self._install_dependencies(interpreter)
        return interpreter

    def _install_python(self, target: Path) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        installer = self.runtime_dir / f"python-{PYTHON_VERSION}-amd64.exe"
        last_error: Exception | None = None
        for url in PYTHON_URLS:
            try:
                self._update(
                    "installing_python",
                    "正在下载并安装应用私有 Python 3.11",
                    detail=Path(url).name,
                )
                self._download(url, installer)
                break
            except SetupStopped:
                raise
            except Exception as exc:
                last_error = exc
                self._write_log(f"Python 下载源失败，尝试回退：{url}：{exc}")
        else:
            raise SetupError(f"Python 3.11 下载失败：{last_error}")

        self._verify_installer(installer)
        self._update("installing_python", "正在安装应用私有 Python 3.11")
        self._run(
            [
                str(installer),
                "/quiet",
                "InstallAllUsers=0",
                f"TargetDir={self._python_dir}",
                "PrependPath=0",
                "Include_launcher=0",
                "InstallLauncherAllUsers=0",
                "Include_doc=0",
                "Include_test=0",
                "Include_pip=1",
                "Shortcuts=0",
            ]
        )
        if not target.is_file() or not self._probe(target, dependencies=False):
            raise SetupError("Python 3.11 安装后验证失败")

    def _verify_installer(self, installer: Path) -> None:
        # -Command 后的参数不会进入 $args，路径通过环境变量传递
        script = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "$p = $env:KARAOKE_PYTHON_INSTALLER; "
            "$signature = Get-AuthenticodeSignature -LiteralPath $p; "
            "if ($null -eq $signature.SignerCertificate -or $signature.Status -ne 'Valid' "
            "-or $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation') "
            "{ throw 'Python 安装程序数字签名校验失败' }"
        )
        environment = os.environ.copy()
        environment["KARAOKE_PYTHON_INSTALLER"] = str(installer)
        self._run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env=environment,
        )

    def _install_dependencies(self, interpreter: str) -> None:
        def command(*packages: str, index: str) -> list[str]:
            # torch 体积大，放宽单次读取超时并增加重试，避免慢网络中途失败
            return [
                interpreter,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-input",
                "--timeout",
                "120",
                "--retries",
                "5",
                *packages,
                "--index-url",
                index,
            ]

        self._update("installing_dependencies", "正在安装 CPU 版 torch 与 torchaudio")
        self._run_with_fallback(
            [command("torch", "torchaudio", index=index) for index in TORCH_URLS],
            "torch / torchaudio 安装失败",
        )
        self._update("installing_dependencies", "正在安装 demucs 与 faster-whisper")
        self._run_with_fallback(
            [command("demucs", "faster-whisper", index=index) for index in PYPI_URLS],
            "demucs / faster-whisper 安装失败",
        )

    def _run_with_fallback(self, commands: list[list[str]], message: str) -> None:
        last_error: Exception | None = None
        for command in commands:
            try:
                self._run(command)
                return
            except SetupStopped:
                raise
            except Exception as exc:
                last_error = exc
                self._write_log(f"安装源失败，尝试回退：{command[-1]}：{exc}")
        raise SetupError(f"{message}：{last_error}")

    def _prepare_models(self, interpreter: str) -> None:
        self._update("downloading_demucs", "正在准备 htdemucs 人声分离模型")
        environment = os.environ.copy()
        environment["TORCH_HOME"] = str(self.data_dir / "cache" / "torch")
        environment["HF_HOME"] = str(self.data_dir / "cache" / "hf")
        # 国内镜像优先，只接受白名单端点，其余回退默认镜像
        environment["HF_ENDPOINT"] = _safe_hf_endpoint()
        environment["HF_HUB_ETAG_TIMEOUT"] = "15"
        environment["HF_HUB_DOWNLOAD_TIMEOUT"] = "60"
        # Xet CDN 在部分国内网络不可达，禁用后走普通 HTTP 下载
        environment["HF_HUB_DISABLE_XET"] = "1"
        self._run(
            [interpreter, str(WORKER_SCRIPT), "--prepare-models"],
            env=environment,
            timeout=1800,
        )

        if not self._whisper_ready():
            self._download_whisper_model(interpreter)

    def _download_modelscope_model(self, repo_id: str) -> None:
        """从国内 ModelScope 拉取模型文件；按官方接口列文件后逐个下载并校验大小。"""
        api = f"{MODELSCOPE_ENDPOINT}/{repo_id}/repo/files?Revision=master&Root="
        with urllib.request.urlopen(api, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
        data = payload.get("Data") if isinstance(payload, dict) else None
        raw_files = data.get("Files") if isinstance(data, dict) else None
        blobs = [
            item
            for item in raw_files or []
            if isinstance(item, dict) and item.get("Type") == "blob" and item.get("Name")
        ]
        if not blobs:
            raise SetupError("ModelScope 未返回可下载的模型文件")
        total = sum(int(item.get("Size") or 0) for item in blobs) or None
        self.model_dir.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        for item in blobs:
            if self._stop.is_set():
                raise SetupStopped()
            name = str(item["Name"])
            if Path(name).name != name:
                continue
            expected = int(item.get("Size") or 0)
            target = self.model_dir / name
            if target.is_file() and target.stat().st_size == expected:
                downloaded += expected
                continue
            url = (
                f"{MODELSCOPE_ENDPOINT}/{repo_id}/repo"
                f"?Revision=master&FilePath={urllib.parse.quote(name)}"
            )
            temporary = target.with_name(target.name + ".part")
            temporary.unlink(missing_ok=True)
            try:
                with urllib.request.urlopen(url, timeout=60) as response:
                    with temporary.open("wb") as output:
                        while True:
                            if self._stop.is_set():
                                raise SetupStopped()
                            chunk = response.read(1024 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                            downloaded += len(chunk)
                            if total:
                                with self._lock:
                                    percent = min(100.0, downloaded * 100.0 / total)
                                    self._state["percent"] = percent
                                    self._state["message"] = (
                                        f"正在下载 faster-whisper-{self._model_size}"
                                        f" 歌词识别模型（{percent:.0f}%）"
                                    )
                                    self._state["updated_at"] = _utc_now()
                if expected and temporary.stat().st_size != expected:
                    raise SetupError(f"ModelScope 文件大小不匹配：{name}")
                os.replace(temporary, target)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise

    def _download_whisper_model(self, interpreter: str) -> None:
        self._update(
            "downloading_whisper", f"正在准备 faster-whisper-{self._model_size} 模型"
        )
        if self._whisper_ready():
            return
        self.model_dir.parent.mkdir(parents=True, exist_ok=True)
        modelscope_repo = MODELSCOPE_MODELS.get(self._model_size)
        if modelscope_repo:
            try:
                self._download_modelscope_model(modelscope_repo)
                if self._whisper_ready():
                    self._write_log(f"已从 ModelScope 下载模型：{modelscope_repo}")
                    return
                self._write_log("ModelScope 文件不完整，改走 HuggingFace 镜像")
            except SetupStopped:
                raise
            except Exception as exc:
                self._write_log(f"ModelScope 下载失败，改走 HuggingFace 镜像：{exc}")
        repo_id = WHISPER_MODELS[self._model_size]
        last_error: Exception | None = None
        for endpoint in HF_ENDPOINTS:
            environment = os.environ.copy()
            environment["HF_ENDPOINT"] = endpoint
            environment["HF_HOME"] = str(self.data_dir / "cache" / "hf")
            environment["HF_HUB_DISABLE_XET"] = "1"
            environment.pop("HF_TOKEN", None)
            environment.pop("HUGGING_FACE_HUB_TOKEN", None)
            try:
                self._run(
                    [
                        interpreter,
                        "-c",
                        "import sys; from huggingface_hub import snapshot_download; "
                        "snapshot_download(repo_id=sys.argv[2], local_dir=sys.argv[1])",
                        str(self.model_dir),
                        repo_id,
                    ],
                    env=environment,
                )
                break
            except SetupStopped:
                raise
            except Exception as exc:
                last_error = exc
                self._write_log(f"Whisper 下载源失败，尝试回退：{endpoint}：{exc}")
        else:
            raise SetupError(f"{repo_id} 下载失败：{last_error}")

    def _validate_environment(self, interpreter: str) -> None:
        self._update("validating", "正在验证歌词对齐环境与模型")
        self._run(
            [
                interpreter,
                "-c",
                "import sys; from pathlib import Path; "
                "import torch, torchaudio, demucs, faster_whisper; "
                "root = Path(sys.argv[1]); "
                "assert all((root / name).is_file() "
                "for name in ('config.json', 'model.bin', 'tokenizer.json')); "
                "assert (root / 'vocabulary.txt').is_file() "
                "or (root / 'vocabulary.json').is_file()",
                str(self.model_dir),
            ]
        )

    def _download(self, url: str, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".part")
        temporary.unlink(missing_ok=True)
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                raw_length = response.headers.get("Content-Length")
                try:
                    total = int(raw_length) if raw_length is not None else 0
                except (TypeError, ValueError):
                    total = 0
                total = total if total > 0 else None
                with self._lock:
                    self._state["percent"] = 0.0 if total else None
                    self._state["updated_at"] = _utc_now()
                downloaded = 0
                with temporary.open("wb") as output:
                    while True:
                        if self._stop.is_set():
                            raise SetupStopped()
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        downloaded += len(chunk)
                        if total:
                            with self._lock:
                                self._state["percent"] = min(100.0, downloaded * 100.0 / total)
                                self._state["updated_at"] = _utc_now()
                if total is not None and downloaded != total:
                    raise SetupError("下载内容长度不完整")
            os.replace(temporary, target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def _observe_progress(self, line: str) -> None:
        """把下载输出中的百分比写入状态，让界面显示真实进度条。"""
        match = _PERCENT.search(line)
        if not match:
            return
        with self._lock:
            phase = self._state.get("phase")
            if phase == "downloading_demucs":
                message = "正在下载 htdemucs 人声分离模型"
            elif phase == "downloading_whisper":
                message = f"正在下载 faster-whisper-{self._model_size} 歌词识别模型"
            else:
                return
            percent = min(100.0, max(0.0, float(match.group(1))))
            self._state["message"] = f"{message} {percent:.0f}%"
            self._state["percent"] = percent
            self._state["updated_at"] = _utc_now()

    def _run(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> int:
        if self._stop.is_set():
            raise SetupStopped()
        self._write_log("执行：" + " ".join(command))
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        # 子进程（Python worker）在 Windows 上默认按控制台代码页（GBK）输出中文，
        # 与父进程的 UTF-8 解码不一致会产生乱码，这里统一强制 UTF-8 输出。
        environment = dict(env) if env is not None else os.environ.copy()
        environment.setdefault("PYTHONIOENCODING", "utf-8")
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        with self._process_lock:
            self._process = process
        if self._stop.is_set():
            process.terminate()
        last_line = ""

        def handle_line(raw: str) -> None:
            nonlocal last_line
            line = raw.strip()
            if not line:
                return
            last_line = line
            self._write_log(line)
            self._detail(line)
            self._observe_progress(line)

        try:
            if process.stdout is not None:
                buffer = ""
                while True:
                    chunk = process.stdout.read(256)
                    if not chunk:
                        break
                    buffer += chunk
                    while True:
                        indexes = [
                            index
                            for index in (buffer.find("\n"), buffer.find("\r"))
                            if index >= 0
                        ]
                        if not indexes:
                            break
                        index = min(indexes)
                        handle_line(buffer[:index])
                        buffer = buffer[index + 1 :]
                handle_line(buffer)
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.wait(timeout=5)
                raise SetupError(
                    f"命令执行超时（{timeout:.0f} 秒）：{_sanitize(last_line)}"
                ) from exc
        finally:
            if process.stdout is not None:
                process.stdout.close()
            with self._process_lock:
                if self._process is process:
                    self._process = None
        if check and returncode != 0:
            if self._stop.is_set():
                raise SetupStopped()
            raise SetupError(f"命令执行失败（退出码 {returncode}）：{_sanitize(last_line)}")
        return returncode

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
        with self._process_lock:
            process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
