import json
import logging
import os
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

logger = logging.getLogger(__name__)
_HARDENED_PATHS: set[str] = set()

DEFAULT_RUNNINGHUB_WORKFLOW_ID = "2125927455889383426"
ComputeDevice = Literal["auto", "cpu", "cuda"]
AlignmentModelSize = Literal["small", "medium", "large-v3"]
GenerationEngine = Literal["api", "local"]
# release=队列空闲 30 秒后释放；resident=常驻；idle=空闲 N 分钟后释放
VramPolicy = Literal["release", "resident", "idle"]


def _is_windows() -> bool:
    return os.name == "nt"


def _restrict_permissions(path: Path) -> None:
    """把密钥文件权限收紧为仅当前用户可读写；Windows 没有 chmod 语义，改用 icacls。"""
    target = str(path)
    if target in _HARDENED_PATHS:
        return
    if not _is_windows():
        try:
            os.chmod(path, 0o600)
            _HARDENED_PATHS.add(target)
        except OSError as exc:
            logger.warning("收紧密钥文件权限失败：%s", exc)
        return
    username = os.environ.get("USERNAME", "")
    if not username:
        return
    user = f"{os.environ.get('USERDOMAIN', '')}\\{username}"
    try:
        result = subprocess.run(
            ["icacls", target, "/inheritance:r", "/grant:r", f"{user}:(F)"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("收紧密钥文件权限失败：%s", exc)
        return
    if result.returncode == 0:
        _HARDENED_PATHS.add(target)


class RunningHubSettings(BaseModel):
    api_key: str = ""
    workflow_id: str = Field(
        default=DEFAULT_RUNNINGHUB_WORKFLOW_ID,
        min_length=1,
        max_length=128,
    )


class LlmSettings(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""


class AlignmentSettings(BaseModel):
    # auto 表示首次启动时按本机 CUDA 是否可用来决定默认值
    compute_device: ComputeDevice = "auto"
    # 只下载并使用选中的模型，避免一次性下载全部权重
    model_size: AlignmentModelSize = "small"


class VramSettings(BaseModel):
    policy: VramPolicy = "idle"
    idle_minutes: int = Field(default=10, ge=5, le=30)


class StoredSettings(BaseModel):
    generation_engine: GenerationEngine = "api"
    runninghub: RunningHubSettings = Field(default_factory=RunningHubSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    alignment: AlignmentSettings = Field(default_factory=AlignmentSettings)
    vram: VramSettings = Field(default_factory=VramSettings)


class ServiceSettings(BaseModel):
    generation_engine: GenerationEngine = "api"
    runninghub_workflow_id: str = DEFAULT_RUNNINGHUB_WORKFLOW_ID
    has_runninghub_key: bool = False
    llm_base_url: str = ""
    llm_model: str = ""
    has_llm_key: bool = False
    alignment_model_size: AlignmentModelSize = "small"
    vram_policy: VramPolicy = "idle"
    vram_idle_minutes: int = 10


class SettingsUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    generation_engine: GenerationEngine | None = None
    runninghub_workflow_id: str | None = Field(default=None, max_length=128)
    runninghub_api_key: SecretStr | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: SecretStr | None = None
    alignment_model_size: AlignmentModelSize | None = None
    vram_policy: VramPolicy | None = None
    vram_idle_minutes: int | None = Field(default=None, ge=5, le=30)

    @field_validator("runninghub_workflow_id")
    @classmethod
    def validate_workflow_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("workflow_id must not be empty")
        return value


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def _read(self) -> StoredSettings:
        if not self.path.exists():
            return StoredSettings()
        try:
            return StoredSettings.model_validate_json(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 文件损坏或无法读取时隔离坏文件并回退默认值，使 GET/PUT 可自愈
            self._quarantine_corrupt()
            return StoredSettings()

    def _quarantine_corrupt(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        try:
            os.replace(self.path, target)
        except OSError:
            pass

    @staticmethod
    def _public(settings: StoredSettings) -> ServiceSettings:
        return ServiceSettings(
            generation_engine=settings.generation_engine,
            runninghub_workflow_id=settings.runninghub.workflow_id,
            has_runninghub_key=bool(settings.runninghub.api_key),
            llm_base_url=settings.llm.base_url,
            llm_model=settings.llm.model,
            has_llm_key=bool(settings.llm.api_key),
            alignment_model_size=settings.alignment.model_size,
            vram_policy=settings.vram.policy,
            vram_idle_minutes=settings.vram.idle_minutes,
        )

    def get_public(self) -> ServiceSettings:
        with self._lock:
            return self._public(self._read())

    def secrets(self) -> StoredSettings:
        with self._lock:
            return self._read()

    def alignment_device(self) -> str:
        """返回用户保存的算力偏好（auto / cpu / cuda）。"""
        with self._lock:
            return self._read().alignment.compute_device

    def set_alignment_device(self, device: ComputeDevice) -> None:
        with self._lock:
            settings = self._read()
            settings.alignment.compute_device = device
            self._write_atomic(settings)

    def alignment_model(self) -> str:
        """返回当前选择的歌词对齐识别模型。"""
        with self._lock:
            return self._read().alignment.model_size

    def generation_engine(self) -> str:
        """返回当前选择的音乐生成引擎：api（云端）或 local（本机）。"""
        with self._lock:
            return self._read().generation_engine

    def vram_policy(self) -> str:
        """返回本地引擎显存驻留策略：release / resident / idle。"""
        with self._lock:
            return self._read().vram.policy

    def vram_idle_minutes(self) -> int:
        """返回 idle 策略下触发释放所需的空闲分钟数。"""
        with self._lock:
            return self._read().vram.idle_minutes

    def update(self, patch: SettingsUpdate) -> ServiceSettings:
        with self._lock:
            settings = self._read()
            if patch.generation_engine is not None:
                settings.generation_engine = patch.generation_engine
            if patch.runninghub_workflow_id is not None:
                settings.runninghub.workflow_id = patch.runninghub_workflow_id
            if patch.runninghub_api_key is not None:
                api_key = patch.runninghub_api_key.get_secret_value().strip()
                if api_key:
                    settings.runninghub.api_key = api_key
            if patch.llm_base_url is not None:
                settings.llm.base_url = patch.llm_base_url.strip()
            if patch.llm_model is not None:
                settings.llm.model = patch.llm_model.strip()
            if patch.llm_api_key is not None:
                api_key = patch.llm_api_key.get_secret_value().strip()
                if api_key:
                    settings.llm.api_key = api_key
            if patch.alignment_model_size is not None:
                settings.alignment.model_size = patch.alignment_model_size
            if patch.vram_policy is not None:
                settings.vram.policy = patch.vram_policy
            if patch.vram_idle_minutes is not None:
                settings.vram.idle_minutes = patch.vram_idle_minutes

            self._write_atomic(settings)
            return self._public(settings)

    def _write_atomic(self, settings: StoredSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f"{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(
                    settings.model_dump(),
                    temporary,
                    ensure_ascii=False,
                    indent=2,
                )
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            _restrict_permissions(temporary_path)
            os.replace(temporary_path, self.path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
