import json
import logging
import os
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from app.secret_store import protect_secret, unprotect_secret
from app.yue2_engine import DEFAULT_MODEL_VARIANT, MODEL_VARIANTS, normalize_model_variant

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


def _restrict_permissions(path: Path) -> bool:
    """把密钥文件权限收紧为仅当前用户可读写；返回是否成功。"""
    target = str(path)
    if target in _HARDENED_PATHS:
        return True
    if not _is_windows():
        try:
            os.chmod(path, 0o600)
            _HARDENED_PATHS.add(target)
            return True
        except OSError as exc:
            logger.warning("收紧密钥文件权限失败：%s", exc)
            return False
    username = os.environ.get("USERNAME", "")
    if not username:
        logger.warning("收紧密钥文件权限失败：无法获取当前用户名")
        return False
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
        return False
    if result.returncode != 0:
        logger.warning("收紧密钥文件权限失败：icacls 返回 %s", result.returncode)
        return False
    _HARDENED_PATHS.add(target)
    return True


# 本机回环地址允许使用 http（本地 Ollama / LM Studio 等）
_LOCAL_LLM_HOSTS = {"127.0.0.1", "localhost", "::1"}


def normalize_llm_base_url(value: str) -> str:
    """校验并返回大模型接口地址；空串表示未配置。不合法时抛 ValueError。"""
    value = value.strip()
    if not value:
        return ""
    if len(value) > 300:
        raise ValueError("大模型接口地址过长（不能超过 300 个字符）")
    parsed = urlparse(value)
    if parsed.username or parsed.password:
        raise ValueError("大模型接口地址不能包含用户名或密码")
    if not parsed.hostname:
        raise ValueError("大模型接口地址必须包含主机名，例如 https://api.example.com/v1")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return value
    if scheme == "http" and parsed.hostname.lower() in _LOCAL_LLM_HOSTS:
        return value
    raise ValueError(
        "大模型接口地址只允许 https://；本机服务可使用 http://127.0.0.1、"
        "http://localhost 或 http://[::1]"
    )


class RunningHubSettings(BaseModel):
    api_key: str = ""
    workflow_id: str = Field(
        default=DEFAULT_RUNNINGHUB_WORKFLOW_ID,
        min_length=1,
        max_length=128,
    )


class LlmSettings(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    base_url: str = ""
    model: str = ""
    api_key: str = ""

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return normalize_llm_base_url(value)


class AlignmentSettings(BaseModel):
    # auto 表示首次启动时按本机 CUDA 是否可用来决定默认值
    compute_device: ComputeDevice = "auto"
    # 只下载并使用选中的模型，避免一次性下载全部权重
    model_size: AlignmentModelSize = "small"


class VramSettings(BaseModel):
    policy: VramPolicy = "idle"
    idle_minutes: int = Field(default=10, ge=5, le=30)


class LocalEngineSettings(BaseModel):
    # 3B 主模型的 GGUF 量化规格；切换后只下载新规格，旧文件保留
    model_variant: str = DEFAULT_MODEL_VARIANT

    @field_validator("model_variant")
    @classmethod
    def validate_model_variant(cls, value: str) -> str:
        if value not in MODEL_VARIANTS:
            allowed = "、".join(MODEL_VARIANTS)
            raise ValueError(f"不支持的本地模型规格，可选值：{allowed}")
        return value


class StoredSettings(BaseModel):
    generation_engine: GenerationEngine = "api"
    runninghub: RunningHubSettings = Field(default_factory=RunningHubSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    alignment: AlignmentSettings = Field(default_factory=AlignmentSettings)
    vram: VramSettings = Field(default_factory=VramSettings)
    local: LocalEngineSettings = Field(default_factory=LocalEngineSettings)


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
    local_model_variant: str = DEFAULT_MODEL_VARIANT
    security_warning: str | None = None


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
    local_model_variant: str | None = None

    @field_validator("local_model_variant")
    @classmethod
    def validate_local_model_variant(cls, value: str | None) -> str | None:
        if value is not None and value not in MODEL_VARIANTS:
            allowed = "、".join(MODEL_VARIANTS)
            raise ValueError(f"不支持的本地模型规格，可选值：{allowed}")
        return value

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
        self.permission_warning: str | None = None

    def _read(self) -> StoredSettings:
        if not self.path.exists():
            return StoredSettings()
        try:
            settings = StoredSettings.model_validate_json(
                self.path.read_text(encoding="utf-8")
            )
        except ValidationError:
            # 旧配置可能含不符合新规则的字段（如非 https 的大模型地址）：
            # 读取时保留原值，不隔离用户文件，等到下次更新再由校验拦截。
            settings = self._read_lenient()
        except (OSError, ValueError):
            # 文件损坏或无法读取时隔离坏文件并回退默认值，使 GET/PUT 可自愈
            self._quarantine_corrupt()
            return StoredSettings()
        # 磁盘上是 DPAPI 密文，内存中还原为明文，保持接口契约不变
        settings.runninghub.api_key = unprotect_secret(settings.runninghub.api_key)
        settings.llm.api_key = unprotect_secret(settings.llm.api_key)
        return settings

    def _read_lenient(self) -> StoredSettings:
        """校验失败时按字段构造，尽量保留用户已保存的值。"""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings.json 不是对象")
        except (OSError, ValueError):
            self._quarantine_corrupt()
            return StoredSettings()

        def section(cls: type[BaseModel], key: str) -> BaseModel:
            data = raw.get(key) or {}
            if not isinstance(data, dict):
                data = {}
            try:
                return cls.model_validate(data)
            except ValidationError:
                return cls.model_construct(**data)

        engine = raw.get("generation_engine", "api")
        if engine not in ("api", "local"):
            engine = "api"
        local = section(LocalEngineSettings, "local")
        # 手改配置可能写入未知规格：回退默认值，避免界面出现无效选项
        local.model_variant = normalize_model_variant(getattr(local, "model_variant", None))
        return StoredSettings.model_construct(
            generation_engine=engine,
            runninghub=section(RunningHubSettings, "runninghub"),
            llm=section(LlmSettings, "llm"),
            alignment=section(AlignmentSettings, "alignment"),
            vram=section(VramSettings, "vram"),
            local=local,
        )

    def _quarantine_corrupt(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        try:
            os.replace(self.path, target)
        except OSError:
            pass

    def _public(self, settings: StoredSettings) -> ServiceSettings:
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
            local_model_variant=settings.local.model_variant,
            security_warning=self.permission_warning,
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

    def local_model_variant(self) -> str:
        """返回本地主模型的 GGUF 规格（q5_k_m / q6_k / q8_0）。"""
        with self._lock:
            return self._read().local.model_variant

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
            if patch.local_model_variant is not None:
                settings.local.model_variant = patch.local_model_variant

            self._write_atomic(settings)
            return self._public(settings)

    def _write_atomic(self, settings: StoredSettings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 写盘前构造副本并加密密钥，磁盘上不得出现明文
        payload = settings.model_dump()
        payload["runninghub"]["api_key"] = protect_secret(settings.runninghub.api_key)
        payload["llm"]["api_key"] = protect_secret(settings.llm.api_key)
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
                    payload,
                    temporary,
                    ensure_ascii=False,
                    indent=2,
                )
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            hardened = _restrict_permissions(temporary_path)
            self.permission_warning = (
                None
                if hardened
                else "无法收紧设置文件权限，请确认数据目录位于本机 NTFS 磁盘"
            )
            os.replace(temporary_path, self.path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
