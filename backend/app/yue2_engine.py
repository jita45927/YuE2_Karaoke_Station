"""本地 YuE2 引擎客户端与模型下载器。

引擎是随安装包分发的独立 HTTP 服务（yue-server.exe），只监听回环地址；
模型体积较大，不随安装包分发，切换到本地引擎后按需下载到数据目录。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.models import GenerationRequest

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8087
# 本地引擎健康检查只需毫秒级；端口空闲时 Windows 防火墙可能丢弃 SYN，
# 过长的超时会让状态接口和设置保存每次白等数秒
HEALTH_TIMEOUT = 0.6
# 引擎启动时写入 <backend>0 的加载行，取最后一条即为本次进程实际使用的后端
_BACKEND_LOG = re.compile(r"\[Load\] KV backend: (\S+)")
_BACKEND_TAIL_BYTES = 256 * 1024
SUBMIT_TIMEOUT = 60
QUERY_TIMEOUT = 15
RESULT_TIMEOUT = 180
MAX_RESULT_BYTES = 256 * 1024 * 1024
START_TIMEOUT = 240
# 上下文需同时容纳完整 CoT 评分（评分阶段最多 4096 token）、300 秒生成预算（约 9000）
# 和提示前缀。12288 在评分偏长时会触发 AR FATAL 上下文溢出，因此留足余量。
MAX_SEQ_TOKENS = 16384
DOWNLOAD_CHUNK = 1024 * 1024
DOWNLOAD_TIMEOUT = 60
HF_REPO = "Serveurperso/YuE2-GGUF"


@dataclass(frozen=True)
class ModelVariant:
    """可选的 3B 主模型量化规格；VAE 所有规格共用。"""

    key: str
    label: str
    file_name: str
    size: int


MODEL_VARIANTS: dict[str, ModelVariant] = {
    "q5_k_m": ModelVariant("q5_k_m", "Q5_K_M（最省显存）", "YuE2-3B-Q5_K_M.gguf", 2622936832),
    "q6_k": ModelVariant("q6_k", "Q6_K（均衡）", "YuE2-3B-Q6_K.gguf", 2943331072),
    "q8_0": ModelVariant("q8_0", "Q8_0（高质量）", "YuE2-3B-Q8_0.gguf", 3810232064),
}
DEFAULT_MODEL_VARIANT = "q8_0"
VAE_FILE = ("YuE2-Vae-F32.gguf", 530497344)
# 未指定规格时沿用原有行为：Q8_0 + VAE F32
MODEL_FILES = (
    (MODEL_VARIANTS[DEFAULT_MODEL_VARIANT].file_name, MODEL_VARIANTS[DEFAULT_MODEL_VARIANT].size),
    VAE_FILE,
)


def normalize_model_variant(value: str | None) -> str:
    """未知规格回退默认值，保证旧配置也能正常启动。"""
    return value if value in MODEL_VARIANTS else DEFAULT_MODEL_VARIANT


def model_files(variant: str | None = None) -> tuple[tuple[str, int], ...]:
    """当前规格所需的（文件名, 期望字节数）列表：主模型 + VAE。"""
    selected = MODEL_VARIANTS[normalize_model_variant(variant)]
    return ((selected.file_name, selected.size), VAE_FILE)
# 只信任这三个 HuggingFace 端点，防止任意 HF_ENDPOINT 把下载引向不受信任的主机
ALLOWED_HF_ENDPOINTS = (
    "https://www.modelscope.cn",
    "https://hf-mirror.com",
    "https://huggingface.co",
)
DEFAULT_HF_ENDPOINT = "https://hf-mirror.com"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_VERIFY_CACHE: dict[str, tuple[int, int, int, bool]] = {}
_VERIFY_LOCK = threading.Lock()

# 本地引擎与模型下载都不走系统代理：回环地址被代理劫持会直接失败。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class LocalEngineError(RuntimeError):
    """message 直接面向用户。"""


class LocalEngineUnavailable(LocalEngineError):
    pass


class LocalEngineNotFound(LocalEngineError):
    pass


class LocalModelsMissing(LocalEngineError):
    pass


class ModelDownloadError(LocalEngineError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_port() -> int:
    raw = os.environ.get("KARAOKE_YUE2_PORT", "").strip()
    if raw:
        try:
            port = int(raw)
        except ValueError:
            port = 0
        if 0 < port < 65536:
            return port
    return DEFAULT_PORT


def _candidate_engine_dirs() -> list[Path]:
    directories: list[Path] = []
    configured = os.environ.get("KARAOKE_YUE2_ENGINE_DIR", "").strip()
    if configured:
        directories.append(Path(configured))
    directories.append(PROJECT_ROOT / "build" / "yue2-engine")
    # 开发态兜底：直接复用参考项目的构建产物；打包后由安装包内目录优先。
    directories.append(Path(r"E:\comfyui\_yue2\engines\yue2\build\Release"))
    return directories


def resolve_engine_dir(engine_dir: Path | str | None = None) -> Path | None:
    candidates = [Path(engine_dir)] if engine_dir else []
    candidates.extend(_candidate_engine_dirs())
    for candidate in candidates:
        if (candidate / "yue-server.exe").is_file():
            return candidate.resolve()
    return None


def _parse_multipart(body: bytes, content_type: str) -> list[tuple[str, bytes]]:
    boundary = ""
    for token in content_type.split(";"):
        token = token.strip()
        if token.lower().startswith("boundary="):
            boundary = token.split("=", 1)[1].strip('"')
    if not boundary:
        raise LocalEngineError("本地引擎返回的结果缺少 multipart 边界")
    parts: list[tuple[str, bytes]] = []
    for raw in body.split(b"--" + boundary.encode("utf-8")):
        if raw.startswith(b"\r\n"):
            raw = raw[2:]
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        if not raw or raw == b"--":
            continue
        head, separator, content = raw.partition(b"\r\n\r\n")
        if not separator:
            continue
        parts.append((head.decode("latin-1"), content))
    return parts


def _is_gguf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"GGUF"
    except OSError:
        return False


def _file_complete(path: Path, expected: int) -> bool:
    """只按大小与 GGUF 头判断，供规格列表展示使用，避免逐个计算 SHA256。"""
    try:
        return path.is_file() and path.stat().st_size == expected and _is_gguf(path)
    except OSError:
        return False


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_model_sha256(path: Path) -> tuple[bool, str]:
    """校验模型完整 SHA256；旁路 .sha256 缺失时写入首次信任值。"""
    sidecar = path.with_name(path.name + ".sha256")
    try:
        digest = _file_sha256(path)
    except OSError as exc:
        return False, f"无法读取模型文件 {path.name}：{exc}"
    try:
        if sidecar.is_file():
            content = sidecar.read_text(encoding="utf-8", errors="replace").split()
            expected = content[0].lower() if content else ""
            if expected and expected != digest:
                return False, (
                    f"模型文件 {path.name} 的 SHA256 校验失败，文件可能已损坏，请重新下载"
                )
            if expected == digest:
                return True, ""
        sidecar.write_text(digest + "\n", encoding="utf-8")
    except OSError:
        # 旁路文件写失败不应阻止首次信任加载
        pass
    return True, ""


def _model_verified(path: Path) -> bool:
    """带缓存的 SHA256 校验，避免每次状态查询都重算数百 MB 的模型。"""
    try:
        stat = path.stat()
    except OSError:
        return False
    sidecar = path.with_name(path.name + ".sha256")
    try:
        sidecar_stamp = sidecar.stat().st_mtime_ns if sidecar.is_file() else -1
    except OSError:
        sidecar_stamp = -1
    key = str(path)
    stamp = (stat.st_mtime_ns, stat.st_size, sidecar_stamp)
    with _VERIFY_LOCK:
        cached = _VERIFY_CACHE.get(key)
        if cached is not None and cached[:3] == stamp:
            return cached[3]
    ok, reason = verify_model_sha256(path)
    if not ok:
        logger.warning("模型校验未通过：%s", reason)
    with _VERIFY_LOCK:
        _VERIFY_CACHE[key] = (*stamp, ok)
    return ok


def request_payload(request: GenerationRequest) -> dict:
    """把站内生成参数映射成 yue-server 的 Yue2Request。"""
    return {
        "style": request.style,
        "lyrics": request.lyrics,
        "abc": request.abc,
        "cot": request.cot,
        "duration": request.duration_seconds,
        "lm_seed": request.lm_seed if request.lm_seed is not None else request.seed,
        "seed": request.seed,
        "steps": request.steps,
        "cfg_scale": request.cfg,
        "lm_batch_size": 1,
        "synth_batch_size": 1,
        "output_format": "mp3",
    }


class ModelDownloader:
    """后台下载本地模型；支持断点续传、进度快照与失败重试。"""

    def __init__(
        self,
        model_dir: Path,
        *,
        variant: str = DEFAULT_MODEL_VARIANT,
        files: tuple[tuple[str, int], ...] | None = None,
        base_urls: list[str] | None = None,
        sleep=time.sleep,
    ) -> None:
        self.model_dir = model_dir
        self._files_override = files
        self._variant = normalize_model_variant(variant)
        self.files = files or model_files(self._variant)
        self.base_urls = base_urls or self._default_base_urls()
        self._sleep = sleep
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = {
            "state": "idle",
            "message": "",
            "downloaded_bytes": 0,
            "total_bytes": sum(size for _, size in self.files),
            "percent": 0.0,
            "files": [
                {"name": name, "downloaded": 0, "total": size, "done": False}
                for name, size in self.files
            ],
            "error": None,
            "updated_at": _utc_now(),
        }
        self._refresh_idle_state()

    @staticmethod
    def _default_base_urls() -> list[str]:
        configured = os.environ.get("KARAOKE_YUE2_MODEL_BASE", "").strip()
        if configured:
            return [configured.rstrip("/") + "/"]
        endpoint = os.environ.get("HF_ENDPOINT", "").strip().rstrip("/")
        if endpoint and endpoint not in ALLOWED_HF_ENDPOINTS:
            logger.warning(
                "HF_ENDPOINT 不在允许列表内，已回退到默认镜像 %s", DEFAULT_HF_ENDPOINT
            )
            endpoint = ""
        bases = [f"{endpoint or DEFAULT_HF_ENDPOINT}/{HF_REPO}/resolve/main/"]
        bases.append(f"https://huggingface.co/{HF_REPO}/resolve/main/")
        return list(dict.fromkeys(bases))

    def _snapshot_locked(self) -> dict:
        return json.loads(json.dumps(self._state, ensure_ascii=False))

    @property
    def variant(self) -> str:
        return self._variant

    def snapshot(self) -> dict:
        with self._lock:
            return {**self._snapshot_locked(), "variant": self._variant}

    def set_variant(self, variant: str) -> dict:
        """切换主模型规格：停止旧下载并按新文件重置进度，已下载的旧规格保留。"""
        variant = normalize_model_variant(variant)
        if self._files_override is not None or variant == self._variant:
            return self.snapshot()
        self.cancel()
        files = model_files(variant)
        with self._lock:
            self._variant = variant
            self.files = files
            self._state.update(
                downloaded_bytes=0,
                total_bytes=sum(size for _, size in files),
                percent=0.0,
                files=[
                    {"name": name, "downloaded": 0, "total": size, "done": False}
                    for name, size in files
                ],
                error=None,
                updated_at=_utc_now(),
            )
        self._refresh_idle_state()
        return self.snapshot()

    def model_paths(self) -> tuple[Path, Path]:
        return tuple(self.model_dir / name for name, _ in self.files)  # type: ignore[return-value]

    def is_ready(self) -> bool:
        for name, size in self.files:
            path = self.model_dir / name
            if not path.is_file() or path.stat().st_size != size or not _is_gguf(path):
                return False
            if not _model_verified(path):
                return False
        return True

    def _refresh_idle_state(self) -> None:
        ready = self.is_ready()
        with self._lock:
            if ready:
                self._state.update(
                    state="ready",
                    message="本地模型已就绪",
                    downloaded_bytes=self._state["total_bytes"],
                    percent=100.0,
                    error=None,
                    updated_at=_utc_now(),
                )
            elif self._state["state"] not in {"downloading", "failed"}:
                self._state["state"] = "idle"
                self._state["message"] = "本地模型尚未下载"
                self._state["percent"] = 0.0

    def ensure(self) -> dict:
        """模型未就绪时启动后台下载；已就绪或正在下载时直接返回快照。"""
        if self.is_ready():
            self._refresh_idle_state()
            return self.snapshot()
        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive() and not self._stop.is_set():
                return self._snapshot_locked()
        # 上一次下载正在停止：给它一点时间收尾，避免两个线程同时写同一个 .part。
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._state.update(
                    message="正在停止上一次下载，请稍后重试",
                    updated_at=_utc_now(),
                )
                return self._snapshot_locked()
            self._stop.clear()
            self._state.update(
                state="downloading",
                message="正在准备下载本地模型",
                error=None,
                updated_at=_utc_now(),
            )
            self._thread = threading.Thread(
                target=self._run, name="yue2-model-download", daemon=True
            )
            self._thread.start()
            return self._snapshot_locked()

    def cancel(self) -> dict:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3)
        with self._lock:
            if self._state["state"] == "downloading":
                self._state.update(
                    state="idle",
                    message="模型下载已暂停，切换到本地引擎后会继续",
                    updated_at=_utc_now(),
                )
        return self.snapshot()

    def close(self) -> None:
        self._stop.set()

    def _set_file_progress(self, index: int, downloaded: int) -> None:
        with self._lock:
            files = self._state["files"]
            files[index]["downloaded"] = downloaded
            files[index]["done"] = downloaded >= files[index]["total"]
            total = sum(item["downloaded"] for item in files)
            expected = max(1, self._state["total_bytes"])
            self._state["downloaded_bytes"] = total
            self._state["percent"] = round(min(100.0, total / expected * 100.0), 2)
            name = files[index]["name"]
            self._state["message"] = f"正在下载 {name}（{total / 1024**3:.2f} GB / {expected / 1024**3:.2f} GB）"
            self._state["updated_at"] = _utc_now()

    def _run(self) -> None:
        try:
            for index, (name, expected) in enumerate(self.files):
                if self._stop.is_set():
                    return
                if self._is_complete(name, expected):
                    self._set_file_progress(index, expected)
                    continue
                self._download(index, name, expected)
            if self.is_ready():
                with self._lock:
                    self._state.update(
                        state="ready",
                        message="本地模型已就绪",
                        downloaded_bytes=self._state["total_bytes"],
                        percent=100.0,
                        error=None,
                        updated_at=_utc_now(),
                    )
            else:
                raise ModelDownloadError("模型下载完成但校验未通过，请重试")
        except Exception as exc:
            if self._stop.is_set():
                return
            logger.exception("本地模型下载失败")
            with self._lock:
                self._state.update(
                    state="failed",
                    message="模型下载失败，可重试",
                    error=str(getattr(exc, "reason", exc)),
                    updated_at=_utc_now(),
                )

    def _is_complete(self, name: str, expected: int) -> bool:
        path = self.model_dir / name
        try:
            if not path.is_file() or path.stat().st_size != expected or not _is_gguf(path):
                return False
            return _model_verified(path)
        except OSError:
            return False

    def _download(self, index: int, name: str, expected: int) -> None:
        self.model_dir.mkdir(parents=True, exist_ok=True)
        target = self.model_dir / name
        part = self.model_dir / f"{name}.part"
        if part.exists() and part.stat().st_size > expected:
            part.unlink(missing_ok=True)
        start = part.stat().st_size if part.exists() else 0
        if start:
            self._set_file_progress(index, start)

        last_error: Exception | None = None
        for base in self.base_urls:
            url = base + urllib.parse.quote(name)
            for _ in range(2):
                if self._stop.is_set():
                    return
                start = part.stat().st_size if part.exists() else 0
                try:
                    self._stream(url, part, start, expected, index)
                    if self._stop.is_set():
                        return
                    if part.stat().st_size != expected:
                        raise ModelDownloadError(
                            f"{name} 下载不完整（{part.stat().st_size}/{expected} 字节）"
                        )
                    if not _is_gguf(part):
                        part.unlink(missing_ok=True)
                        raise ModelDownloadError(f"{name} 不是有效的 GGUF 模型")
                    os.replace(part, target)
                    self._set_file_progress(index, expected)
                    return
                except ModelDownloadError as exc:
                    last_error = exc
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    last_error = exc
                self._sleep(1)
        raise ModelDownloadError(
            f"{name} 下载失败：{last_error or '网络不可用'}"
        )

    def _stream(self, url: str, part: Path, start: int, expected: int, index: int) -> None:
        headers = {"Range": f"bytes={start}-"} if start else {}
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            mode = "ab"
            if start and response.status != 206:
                start = 0
                mode = "wb"
            total = expected
            content_range = response.headers.get("Content-Range", "")
            if "/" in content_range:
                try:
                    total = int(content_range.rsplit("/", 1)[1])
                except ValueError:
                    total = expected
            part.parent.mkdir(parents=True, exist_ok=True)
            downloaded = start
            with part.open(mode) as handle:
                while True:
                    if self._stop.is_set():
                        return
                    chunk = response.read(DOWNLOAD_CHUNK)
                    if not chunk:
                        break
                    handle.write(chunk)
                    downloaded += len(chunk)
                    self._set_file_progress(index, min(downloaded, total))
            if downloaded < min(total, expected):
                raise ModelDownloadError("下载连接提前结束")


class Yue2Engine:
    """yue-server.exe 的生命周期与 HTTP 调用封装。"""

    def __init__(
        self,
        model_dir: Path,
        *,
        engine_dir: Path | str | None = None,
        base_url: str | None = None,
        log_path: Path | None = None,
        variant: str = DEFAULT_MODEL_VARIANT,
    ) -> None:
        self.model_dir = Path(model_dir).resolve()
        self.engine_dir = resolve_engine_dir(engine_dir)
        self._variant = normalize_model_variant(variant)
        port = _default_port()
        configured_url = os.environ.get("KARAOKE_YUE2_ENGINE_URL", "").strip()
        self.base_url = (base_url or configured_url or f"http://127.0.0.1:{port}").rstrip("/")
        self.port = _port_from_url(self.base_url, port)
        self.log_path = log_path
        self._lock = threading.RLock()
        self._process: subprocess.Popen | None = None
        self._log_handle = None

    @property
    def server_exe(self) -> Path | None:
        if self.engine_dir is None:
            return None
        exe = self.engine_dir / "yue-server.exe"
        return exe if exe.is_file() else None

    @property
    def installed(self) -> bool:
        return self.server_exe is not None

    @property
    def variant(self) -> str:
        return self._variant

    def set_variant(self, variant: str) -> None:
        """切换主模型规格；下次启动引擎时使用新权重。"""
        self._variant = normalize_model_variant(variant)

    def models_ready(self) -> bool:
        for name, size in model_files(self._variant):
            path = self.model_dir / name
            try:
                if not path.is_file() or path.stat().st_size != size or not _is_gguf(path):
                    return False
                if not _model_verified(path):
                    return False
            except OSError:
                return False
        return True

    def _call(self, method: str, path: str, payload: dict | None, timeout: int) -> dict:
        body = None
        headers: dict[str, str] = {}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path, data=body, method=method, headers=headers
        )
        try:
            with _LOCAL_OPENER.open(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code == 404:
                raise LocalEngineNotFound(f"本地引擎中不存在该任务（HTTP 404）：{detail}") from exc
            raise LocalEngineError(f"本地引擎返回 HTTP {exc.code}：{detail}") from exc
        except urllib.error.URLError as exc:
            raise LocalEngineUnavailable(
                f"本地引擎未就绪（{self.base_url}）：请确认本地引擎已启动"
            ) from exc
        except (TimeoutError, OSError) as exc:
            raise LocalEngineUnavailable(f"本地引擎请求失败：{exc}") from exc
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise LocalEngineError("本地引擎返回格式异常") from exc
        if not isinstance(data, dict):
            raise LocalEngineError("本地引擎返回格式异常")
        if data.get("error"):
            raise LocalEngineError(str(data["error"]))
        return data

    def is_available(self) -> bool:
        process = self._process
        if process is not None and process.poll() is not None:
            # 本进程拉起的引擎已退出：清掉残留引用与日志句柄，再探测端口，
            # 外部启动的同端口引擎仍应视为可用。
            with self._lock:
                self._process = None
                self._close_log()
        try:
            self._call("GET", "/health", None, HEALTH_TIMEOUT)
            return True
        except LocalEngineError:
            return False

    def process_exit_code(self) -> int | None:
        """本进程拉起的引擎退出码；仍在运行或使用外部引擎时为 None。"""
        process = self._process
        if process is None:
            return None
        return process.poll()

    def start(self) -> None:
        with self._lock:
            if self.is_available():
                return
            exe = self.server_exe
            if exe is None:
                raise LocalEngineError(
                    "当前安装包未包含本地 YuE2 引擎运行库，请重新安装完整版本"
                )
            if not self.models_ready():
                raise LocalModelsMissing("本地模型尚未下载完成，请先在应用设置中等待下载")
            self._spawn()

    def _engine_args(self) -> tuple[list[str], Path]:
        """构造引擎启动参数与工作目录。

        yue-server 用 ANSI 文件接口读取模型，路径含中文等非 ASCII 字符时会打不开。
        此时把工作目录切到模型目录、只传纯 ASCII 文件名，绕开该限制。
        """
        exe = self.server_exe
        if exe is None:
            raise LocalEngineError("本地引擎运行库缺失")
        model, vae = (self.model_dir / name for name, _ in model_files(self._variant))
        if str(self.model_dir).isascii():
            cwd = exe.parent
            model_arg, vae_arg = str(model), str(vae)
        else:
            cwd = self.model_dir
            model_arg, vae_arg = model.name, vae.name
        args = [
            str(exe),
            "--model",
            model_arg,
            "--vae",
            vae_arg,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--max-seq",
            str(MAX_SEQ_TOKENS),
        ]
        return args, cwd

    def _spawn(self) -> None:
        process = self._process
        if process is not None:
            if process.poll() is None:
                # 已有存活进程：直接复用，避免重复启动占用端口/显存
                return
            # 旧进程已退出：先清引用与日志句柄，避免覆盖后泄漏旧句柄
            self._process = None
            self._close_log()
        args, cwd = self._engine_args()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = self.log_path.open("ab", buffering=0)
            stdout = self._log_handle
        else:
            stdout = subprocess.DEVNULL
        try:
            self._process = subprocess.Popen(
                args,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.STDOUT if self._log_handle else subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError as exc:
            self._close_log()
            raise LocalEngineError(f"无法启动本地引擎：{exc}") from exc

    def wait_until_ready(self, timeout: float = START_TIMEOUT) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_available():
                return
            process = self._process
            if process is not None and process.poll() is not None:
                detail = self.log_tail()
                raise LocalEngineError(
                    f"本地引擎启动失败（退出码 {process.returncode}）{detail}"
                )
            time.sleep(1)
        raise LocalEngineError("本地引擎启动超时，请查看数据目录 logs/yue2-engine.log")

    def log_tail(self, lines: int = 12) -> str:
        if self.log_path is None or not self.log_path.is_file():
            return ""
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "：" + " / ".join(line for line in content[-lines:] if line.strip())

    def log_size(self) -> int:
        if self.log_path is None:
            return 0
        try:
            return self.log_path.stat().st_size
        except OSError:
            return 0

    def read_log_since(self, offset: int) -> tuple[str, int]:
        """读取引擎日志中 offset 之后的新内容；引擎 stderr 无缓冲，可近实时读取。"""
        if self.log_path is None:
            return "", offset
        try:
            with self.log_path.open("rb") as handle:
                handle.seek(max(0, offset))
                data = handle.read()
                return data.decode("utf-8", errors="replace"), offset + len(data)
        except OSError:
            return "", offset

    def submit(self, request: GenerationRequest) -> str:
        data = self._call("POST", "/synth", request_payload(request), SUBMIT_TIMEOUT)
        job_id = str(data.get("id") or "").strip()
        if not job_id:
            raise LocalEngineError("本地引擎未返回任务 id")
        return job_id

    def status(self, job_id: str) -> str:
        data = self._call(
            "GET", f"/job?id={urllib.parse.quote(job_id)}", None, QUERY_TIMEOUT
        )
        return str(data.get("status") or "unknown")

    def cancel(self, job_id: str) -> None:
        if not job_id:
            raise LocalEngineError("没有可取消的本地任务")
        self._call(
            "POST",
            f"/job?id={urllib.parse.quote(job_id)}&cancel=1",
            None,
            QUERY_TIMEOUT,
        )

    def fetch_audio(self, job_id: str) -> bytes:
        url = f"{self.base_url}/job?id={urllib.parse.quote(job_id)}&result=1"
        request = urllib.request.Request(url)
        try:
            with _LOCAL_OPENER.open(request, timeout=RESULT_TIMEOUT) as response:
                content_type = response.headers.get("Content-Type", "")
                body = response.read(MAX_RESULT_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code == 404:
                raise LocalEngineNotFound(f"本地引擎结果尚未就绪（HTTP 404）：{detail}") from exc
            raise LocalEngineError(f"本地引擎返回 HTTP {exc.code}：{detail}") from exc
        except urllib.error.URLError as exc:
            raise LocalEngineUnavailable(f"本地引擎未就绪：{exc}") from exc
        except (TimeoutError, OSError) as exc:
            raise LocalEngineError(f"本地引擎结果读取失败：{exc}") from exc
        if len(body) > MAX_RESULT_BYTES:
            raise LocalEngineError("本地引擎返回的音频过大")
        for head, content in _parse_multipart(body, content_type):
            if "audio/" in head.lower():
                return content
        raise LocalEngineError("本地引擎结果中没有音频")

    def current_device(self) -> str | None:
        """从引擎日志尾部读取本次进程实际使用的计算后端（如 CUDA0/Vulkan0/CPU）。"""
        path = self.log_path
        if path is None:
            return None
        try:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - _BACKEND_TAIL_BYTES))
                tail = handle.read().decode("utf-8", errors="ignore")
        except OSError:
            return None
        matches = list(_BACKEND_LOG.finditer(tail))
        return matches[-1].group(1) if matches else None

    def _variant_views(self) -> list[dict]:
        """可供选择的规格及本地是否已下载，供设置界面展示。"""
        return [
            {
                "id": key,
                "label": variant.label,
                "file_name": variant.file_name,
                "size": variant.size,
                "downloaded": _file_complete(
                    self.model_dir / variant.file_name, variant.size
                ),
                "selected": key == self._variant,
            }
            for key, variant in MODEL_VARIANTS.items()
        ]

    def snapshot(self, downloader: ModelDownloader | None = None) -> dict:
        running = self.is_available()
        return {
            "installed": self.installed,
            "running": running,
            "models_ready": self.models_ready(),
            "variant": self._variant,
            "variants": self._variant_views(),
            # 未运行时没有可信的“当前后端”，避免展示上一次进程的旧值
            "device": self.current_device() if running else None,
            "url": self.base_url,
            "engine_dir": str(self.engine_dir) if self.engine_dir else None,
            "model_dir": str(self.model_dir),
            "download": downloader.snapshot() if downloader is not None else None,
        }

    def close(self) -> None:
        with self._lock:
            process = self._process
            self._process = None
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=5)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass
            self._close_log()

    def _close_log(self) -> None:
        handle = self._log_handle
        self._log_handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass


def _port_from_url(url: str, fallback: int) -> int:
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.port or fallback
    except ValueError:
        return fallback
