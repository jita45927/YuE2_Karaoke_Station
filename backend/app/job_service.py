from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from app.archive import MusicArchive
from app.gpu import (
    MIN_LOCAL_VRAM_MIB,
    RESIDENT_VRAM_MIB,
    GpuProbe,
    probe_gpu,
    runtime_total_vram_mib,
)
from app.job_logs import JobLogStore
from app.models import CreateGenerationJobRequest, GenerationJob, GenerationRequest
from app.runninghub_client import (
    RunningHubClient,
    RunningHubError,
    UnknownSubmissionError,
    is_permanent_error,
    runninghub_error_message,
)
from app.settings_store import SettingsStore
from app.usage_store import UsageStore, usage_note
from app.yue2_engine import LocalEngineError, LocalEngineNotFound, Yue2Engine

logger = logging.getLogger(__name__)
# 任务日志脱敏：本地绝对路径与第三方响应中的凭据不能写进用户可见日志
_WIN_PATH = re.compile(r"(?i)\b[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n]+\\)*[^\\/:*?\"<>|\r\n]*")
_BEARER_TOKEN = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|secret|password|authorization|signature|sig)\b[\"']?\s*[:=]\s*[\"']?)"
    r"(?:bearer\s+)?([^\s,;&\"'}\]]+)"
)


def _sanitize_log_line(value: object) -> str:
    """把日志中的 Windows 绝对路径和第三方响应里的敏感键值替换为占位符。"""
    text = str(value or "")
    text = _BEARER_TOKEN.sub(lambda match: f"{match.group(1)}<redacted>", text)
    text = _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}<redacted>", text)
    text = _WIN_PATH.sub("<path>", text)
    return text


MAX_QUERY_RETRIES = 90  # 2 秒一次的轮询约 3 分钟，短暂断网不应让付费任务提前失败
# 云端任务总时长上限：查询成功但一直非终态时也要停止等待，避免永久“生成中”
MAX_RUNNING_SECONDS = 1800
# 提交阶段最长等待：提交中崩溃/卡住的任务回收为 unknown，避免永久占用调度
SUBMITTING_TIMEOUT = 300

# 重新生成时追加的版本编号，如《星痕 (2)》《星痕（3）》
_TITLE_VERSION = re.compile(r"\s*[（(](\d+)[)）]\s*$")
# 引擎日志里的请求 JSON（含歌词）不进入任务日志，避免刷屏和泄露内容
_ENGINE_LOG_SKIP = re.compile(r'^\s{2,}"|^\[Server\] Job ')

# 显存/内存不足特征：把 OOM 与普通失败区分开，给出可操作提示
_OOM_LOG = re.compile(
    r"out[ _-]?of[ _-]?memory|outofmemory|\boom\b|bad_alloc|"
    r"failed to allocate|allocation failed|"
    r"not enough (?:gpu |host |device )?memory|insufficient memory|"
    r"vk_error_out_of_device_memory|vk_error_out_of_host_memory",
    re.IGNORECASE,
)
_OOM_MESSAGE = (
    "本地引擎显存或内存不足（OOM）：请关闭占用显卡的程序后重试，"
    "或改用云端 RunningHub；也可缩短生成时长。"
)

_LOCAL_PROGRESS_STAGES = (
    (re.compile(r"\[AR\] Score (\d+)/(\d+)"), 2.0, 8.0, "旋律生成"),
    (re.compile(r"\[AR\] Semantic (\d+)/(\d+)"), 10.0, 20.0, "编曲生成"),
    (re.compile(r"\[NAR\] Step (\d+)/(\d+)"), 30.0, 60.0, "音频生成"),
)


def parse_local_progress(line: str) -> tuple[float, str] | None:
    """把本地引擎日志行解析成整体进度百分比与阶段名。"""
    for pattern, base, span, label in _LOCAL_PROGRESS_STAGES:
        match = pattern.search(line)
        if not match:
            continue
        current, total = int(match.group(1)), int(match.group(2))
        ratio = min(1.0, max(0.0, current / total)) if total else 0.0
        return round(base + span * ratio, 1), label
    if "[Store] Load LM" in line:
        return 1.0, "加载语言模型"
    if "[Store] Load NAR" in line:
        return 2.0, "加载音频模型"
    if "[Store] Load VAE" in line:
        return 3.0, "加载声码器"
    if "[VAE] Track" in line:
        return 90.0, "音频解码"
    if "[VAE] Tiled decode done" in line:
        return 98.0, "音频解码完成"
    if "[MP3]" in line:
        return 99.0, "编码 MP3"
    if "[Pipeline] Done" in line:
        return 99.5, "生成完成，准备取回"
    return None


def title_base(title: str) -> str:
    """去掉结尾的版本编号，得到基础歌名。"""
    return _TITLE_VERSION.sub("", title).strip() or title.strip()


def next_version_title(title: str, existing_titles: list[str]) -> str:
    """按现有歌名计算下一个版本编号；原版视为第 1 版。"""
    base = title_base(title)
    highest = 1
    for candidate in existing_titles:
        text = candidate.strip()
        match = _TITLE_VERSION.search(text)
        if match is None or text[: match.start()].strip() != base:
            continue
        highest = max(highest, int(match.group(1)))
    suffix = f" ({highest + 1})"
    trimmed = base[: max(1, 120 - len(suffix))].rstrip()
    return f"{trimmed}{suffix}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _seconds_since(timestamp: str) -> float:
    """返回 UTC 时间戳到当前时刻的秒数；格式异常时按 0 处理，不影响任务推进。"""
    try:
        moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds()


class JobNotFoundError(LookupError):
    pass


class JobConflictError(RuntimeError):
    pass


class GenerationJobService:
    def __init__(
        self,
        data_dir: Path,
        settings: SettingsStore,
        client: RunningHubClient | None = None,
        *,
        local_engine: Yue2Engine | None = None,
        poll_interval: float = 2.0,
        on_audio_ready: Callable[[str], None] | None = None,
        local_gpu_probe: Callable[[], GpuProbe] | None = None,
        usage_store: UsageStore | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.jobs_path = data_dir / "jobs.json"
        self.settings = settings
        self.usage_store = usage_store
        self.client = client or RunningHubClient(settings)
        self.local_engine = local_engine or Yue2Engine(
            data_dir / "models" / "yue2",
            log_path=data_dir / "logs" / "yue2-engine.log",
        )
        self.archive = MusicArchive(data_dir / "music")
        self.logs = JobLogStore(data_dir / "logs" / "jobs")
        self._engine_log_offsets: dict[str, int] = {}
        self._local_progress: dict[str, tuple[float, str]] = {}
        # 记录各本地任务在引擎日志里命中的 OOM 行，失败时据此给出明确提示
        self._local_oom: dict[str, str] = {}
        self.poll_interval = poll_interval
        self._on_audio_ready = on_audio_ready
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._jobs: dict[str, GenerationJob] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 本地引擎显存驻留管理：记录是否用过引擎、最后一次本地任务结束时间
        self._engine_lock = threading.Lock()
        self._engine_in_use = False
        self._last_local_idle_at: float | None = None
        self._release_when_idle = False
        # 仅真实引擎或显式注入探测函数时启用硬件门槛，避免测试替身受宿主显卡影响
        self._local_gpu_probe = local_gpu_probe
        # 显存不足 8 GB 时常驻策略按定时释放执行
        self._resident_blocked = False
        self._load_and_recover()

    def _load_and_recover(self) -> None:
        records = self._read_job_records()
        if records is not None:
            skipped = 0
            for record in records:
                try:
                    job = GenerationJob.model_validate(record)
                except ValueError:
                    # 单条记录字段不兼容时跳过，避免整库无法加载
                    skipped += 1
                    continue
                self._jobs[job.id] = job
            if skipped:
                logger.warning("jobs.json 有 %s 条任务记录无法解析，已跳过", skipped)
        changed = False
        for job in self._jobs.values():
            if job.error:
                friendly_error = runninghub_error_message(job.error)
                if friendly_error != job.error:
                    job.error = friendly_error
                    changed = True
            if job.status == "submitting":
                job.status = "unknown"
                job.status_message = "应用在提交期间退出，结果未知；不会自动重新提交"
                job.updated_at = utc_now()
                self._append_log(job.id, "应用重启：提交结果未知，已停止自动重试")
                changed = True
            elif job.status == "running" and not job.provider_task_id:
                job.status = "unknown"
                job.status_message = "任务缺少云端任务号，无法恢复查询"
                job.updated_at = utc_now()
                self._append_log(job.id, "应用重启：任务缺少任务号，无法恢复查询")
                changed = True
        if changed:
            with self._lock:
                self._save_locked()

    def _read_job_records(self) -> list | None:
        """读取 jobs.json 的任务列表；文件损坏或格式不符时隔离坏文件并返回 None。"""
        if not self.jobs_path.exists():
            return None
        try:
            data = json.loads(self.jobs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._quarantine_corrupt(exc)
            return None
        records = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(records, list):
            self._quarantine_corrupt(ValueError("jobs.json 格式无效"))
            return None
        return records

    def _quarantine_corrupt(self, reason: object) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        target = self.jobs_path.with_name(f"{self.jobs_path.name}.corrupt-{stamp}")
        try:
            os.replace(self.jobs_path, target)
            logger.warning("jobs.json 无法读取（%s），已隔离为 %s", reason, target.name)
        except OSError:
            logger.warning("jobs.json 无法读取（%s），且无法隔离：%s", reason, self.jobs_path)

    def _save_locked(self) -> None:
        self.jobs_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "jobs": [job.model_dump(mode="json") for job in self._jobs.values()],
        }
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.jobs_path.parent,
                prefix="jobs.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(payload, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, self.jobs_path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _job_provider(self) -> str:
        return "local" if self.settings.generation_engine() == "local" else "runninghub"

    def _new_job(
        self,
        body: CreateGenerationJobRequest,
        *,
        batch_id: str | None = None,
        batch_index: int | None = None,
        batch_size: int | None = None,
    ) -> GenerationJob:
        now = utc_now()
        request = GenerationRequest.model_validate(body.model_dump(exclude={"request_id"}))
        return GenerationJob(
            id=uuid.uuid4().hex,
            song_id=uuid.uuid4().hex,
            provider=self._job_provider(),
            status="queued",
            request_id=body.request_id,
            request=request,
            batch_id=batch_id,
            batch_index=batch_index,
            batch_size=batch_size,
            status_message="等待生成",
            created_at=now,
            updated_at=now,
        )

    def create(
        self,
        body: CreateGenerationJobRequest,
        *,
        batch_id: str | None = None,
        batch_index: int | None = None,
        batch_size: int | None = None,
    ) -> GenerationJob:
        with self._condition:
            if body.request_id:
                existing = next(
                    (job for job in self._jobs.values() if job.request_id == body.request_id), None
                )
                if existing is not None:
                    return existing.model_copy(deep=True)
            job = self._new_job(
                body,
                batch_id=batch_id,
                batch_index=batch_index,
                batch_size=batch_size,
            )
            if job.provider == "local" and not self.local_engine.models_ready():
                raise JobConflictError(
                    "本地生成模型尚未下载完成，请先在应用设置中等待模型下载"
                )
            self._jobs[job.id] = job
            try:
                self._save_locked()
            except Exception:
                # 落盘失败必须回滚内存任务，否则 worker 仍会提交云端造成重复扣费
                self._jobs.pop(job.id, None)
                raise
            engine_label = "本机 YuE2" if job.provider == "local" else "云端 RunningHub"
            self._append_log(
                job.id, f"任务已创建：《{job.request.title}》｜生成引擎：{engine_label}"
            )
            self._condition.notify_all()
            return job.model_copy(deep=True)

    def regenerate(
        self,
        song_id: str,
        overrides: dict | None = None,
        *,
        batch_id: str | None = None,
        batch_index: int | None = None,
        batch_size: int | None = None,
    ) -> GenerationJob:
        """沿用该歌曲最近一次任务的参数，换新种子重新登记，并给歌名追加版本编号。

        overrides 用于覆盖本轮已确认的歌词/风格/时长等参数；歌名、种子和请求号始终由系统生成。
        """
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.song_id == song_id]
            if not jobs:
                raise JobNotFoundError(song_id)
            source = max(jobs, key=lambda job: job.created_at)
            title = next_version_title(
                source.request.title,
                [job.request.title for job in self._jobs.values()],
            )
            seed = secrets.randbelow(2147483648)
            lm_seed = (
                secrets.randbelow(2147483648) if source.request.lm_seed is not None else None
            )
            data = source.request.model_dump(exclude={"seed", "lm_seed", "title", "request_id"})
            if overrides:
                allowed = set(CreateGenerationJobRequest.model_fields) - {
                    "title",
                    "seed",
                    "lm_seed",
                    "request_id",
                }
                for key, value in overrides.items():
                    if key in allowed and value is not None:
                        data[key] = value
            body = CreateGenerationJobRequest(
                **data,
                title=title,
                seed=seed,
                lm_seed=lm_seed,
            )
            return self.create(
                body,
                batch_id=batch_id,
                batch_index=batch_index,
                batch_size=batch_size,
            )

    def set_on_audio_ready(self, callback: Callable[[str], None] | None) -> None:
        self._on_audio_ready = callback

    def get(self, job_id: str) -> GenerationJob:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            return job.model_copy(deep=True)

    def list(self) -> list[GenerationJob]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda job: job.created_at, reverse=True)
            return [job.model_copy(deep=True) for job in jobs]

    def list_batch(self, batch_id: str) -> list[GenerationJob]:
        """返回同一批次的任务，按 batch_index 升序（同一时刻只会有 1 个任务执行）。"""
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.batch_id == batch_id]
            jobs.sort(key=lambda job: (job.batch_index if job.batch_index is not None else 0))
            return [job.model_copy(deep=True) for job in jobs]

    def cancel_pending_batch(self, batch_id: str) -> list[GenerationJob]:
        """只取消该批次仍在排队的任务；运行中/已结束的任务保持不变。"""
        with self._condition:
            queued = [
                job
                for job in self._jobs.values()
                if job.batch_id == batch_id and job.status == "queued"
            ]
            for job in queued:
                self._set_status(
                    job.id, expected="queued", status="cancelled", status_message="已取消排队"
                )
            return self.list_batch(batch_id)

    def _gpu_probe_info(self) -> GpuProbe | None:
        """返回硬件门槛探测结果；测试替身引擎默认不启用。"""
        if self._local_gpu_probe is None and not isinstance(self.local_engine, Yue2Engine):
            return None
        return (self._local_gpu_probe or probe_gpu)()

    def _local_job_active(self) -> bool:
        with self._condition:
            return any(
                job.provider == "local" and job.status in {"queued", "submitting", "running"}
                for job in self._jobs.values()
            )

    def _close_local_engine(self) -> bool:
        """停止本地引擎进程并释放显存；有本地任务在跑时拒绝。"""
        if not self._engine_lock.acquire(blocking=False):
            return False
        try:
            if self._local_job_active():
                return False
            try:
                self.local_engine.close()
            except Exception:
                logger.exception("释放本地引擎显存失败")
                return False
            self._engine_in_use = False
            self._last_local_idle_at = None
            self._release_when_idle = False
            logger.info("本地 YuE2 引擎已释放显存")
            return True
        finally:
            self._engine_lock.release()

    def maybe_release_local_engine(self, now: float | None = None) -> bool:
        """按显存驻留策略在空闲时释放引擎；由后台线程周期调用。"""
        if not self._engine_in_use:
            return False
        if self._local_job_active():
            return False
        moment = time.monotonic() if now is None else now
        if self._release_when_idle:
            grace = 0.0
        else:
            policy = self.settings.vram_policy()
            if policy == "resident" and not self._resident_blocked:
                return False
            grace = (
                30.0
                if policy == "release"
                else self.settings.vram_idle_minutes() * 60.0
            )
        idle_since = self._last_local_idle_at
        if idle_since is None or moment - idle_since < grace:
            return False
        return self._close_local_engine()

    def release_local_engine(self) -> dict[str, bool]:
        """手动释放显存；生成中则等结束后自动释放。"""
        if not self._engine_in_use:
            return {"released": False, "busy": False, "running": False}
        if self._local_job_active():
            self._release_when_idle = True
            return {"released": False, "busy": True, "running": True}
        released = self._close_local_engine()
        return {"released": released, "busy": False, "running": self._engine_in_use}

    def request_local_engine_release(self) -> None:
        """切换到云端引擎时调用：空闲立即释放，否则等当前任务结束。"""
        self._release_when_idle = True
        if self._engine_in_use and not self._local_job_active():
            self._close_local_engine()

    def cancel_pending_release(self) -> None:
        """切回本地引擎时取消“空闲后释放”的待办。"""
        self._release_when_idle = False

    def _append_log(self, job_id: str, message: object) -> None:
        """任务日志统一入口：写入前脱敏，避免绝对路径与凭据外泄。"""
        self.logs.append(job_id, _sanitize_log_line(message))

    def _set_status(self, job_id: str, expected: str | None = None, **changes) -> GenerationJob | None:
        with self._condition:
            job = self._jobs.get(job_id)
            if job is None or (expected is not None and job.status != expected):
                return None
            before = (job.status, job.status_message, job.error)
            previous_updated_at = job.updated_at
            previous_values = {key: getattr(job, key) for key in changes}
            # 只有实际变化才刷新 updated_at，避免“无进度的轮询”把总超时不断延后
            changed = any(previous_values[key] != value for key, value in changes.items())
            for key, value in changes.items():
                setattr(job, key, value)
            if changed:
                job.updated_at = utc_now()
            try:
                self._save_locked()
            except Exception:
                # 落盘失败必须回滚内存，否则任务会卡在 submitting 等不落盘的状态
                for key, value in previous_values.items():
                    setattr(job, key, value)
                job.updated_at = previous_updated_at
                raise
            if (
                job.provider == "local"
                and job.status != before[0]
                and job.status
                in {"succeeded", "failed", "cancelled", "download_failed", "unknown"}
                and self._engine_in_use
            ):
                # 本地任务结束即进入显存空闲计时；歌词对齐在独立进程里，不占用引擎
                self._last_local_idle_at = time.monotonic()
            if job.status != before[0]:
                entry = f"状态 {before[0]} → {job.status}：{job.status_message}"
                if job.error:
                    entry += f" | {job.error}"
                self._append_log(job.id, entry)
            elif job.status_message != before[1]:
                self._append_log(job.id, job.status_message or job.status)
            elif job.error != before[2] and job.error:
                self._append_log(job.id, f"错误：{job.error}")
            self._condition.notify_all()
            return job.model_copy(deep=True)

    def cancel(self, job_id: str) -> GenerationJob:
        job = self.get(job_id)
        if job.status == "queued":
            cancelled = self._set_status(
                job_id, expected="queued", status="cancelled", status_message="已取消排队"
            )
            if cancelled is None:
                raise JobConflictError("任务状态已变化，请刷新后重试")
            return cancelled
        if job.status != "running" or not job.provider_task_id:
            raise JobConflictError("当前状态无法安全取消")
        self._append_log(job_id, "正在请求取消任务")
        try:
            self._cancel_provider(job)
        except LocalEngineError as exc:
            raise JobConflictError(str(exc)) from exc
        message = "取消成功" if job.provider == "local" else "云端取消成功"
        # 取消网络调用期间 worker 可能已经完成并归档，必须带 expected 写终态，
        # 不能用 expected=None 把 succeeded 覆盖成 cancelled。
        cancelled = self._set_status(
            job_id, expected="running", status="cancelled", status_message=message
        )
        if cancelled is None:
            current = self.get(job_id)
            if current.status == "running":
                # 极小概率的并发窗口：再尝试一次带条件写入
                cancelled = self._set_status(
                    job_id, expected="running", status="cancelled", status_message=message
                )
                if cancelled is not None:
                    return cancelled
                current = self.get(job_id)
            if current.status in {
                "succeeded",
                "failed",
                "cancelled",
                "download_failed",
                "unknown",
            }:
                raise JobConflictError(
                    f"任务已结束（当前状态：{current.status}），无法取消"
                )
            raise JobConflictError(f"当前状态（{current.status}）无法安全取消")
        return cancelled

    def _cancel_provider(self, job: GenerationJob) -> None:
        if job.provider == "local":
            try:
                self.local_engine.cancel(job.provider_task_id or "")
            except LocalEngineNotFound:
                # 引擎已生成完并清理了任务：视为无需取消。
                return
            return
        result = self.client.cancel(job.provider_task_id or "")
        if not result.get("ok"):
            raise RunningHubError("云端拒绝取消")

    def delete(self, job_id: str) -> None:
        """彻底删除一个任务记录（同时清掉 jobs.json 中的条目）。正在运行的任务先 cancel 再删。"""
        with self._condition:
            job = self._jobs.get(job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            self._cancel_remote_locked(job)
            self._discard_locked(job_id, "任务已删除")

    def delete_song_jobs(self, song_id: str) -> None:
        """删除某首歌的全部任务。先取消云端任务，再置 cancelled 并移除记录，阻断在途提交/归档。"""
        with self._condition:
            targets = [job for job in self._jobs.values() if job.song_id == song_id]
            for job in targets:
                self._cancel_remote_locked(job)
            for job in targets:
                if job.id in self._jobs:
                    self._discard_locked(job.id, "歌曲已删除")

    def _cancel_remote_locked(self, job: GenerationJob) -> None:
        """在任务锁内取消运行中的任务；取消失败抛错，避免留下无跟踪的付费任务。"""
        if job.status != "running" or not job.provider_task_id:
            return
        try:
            self._cancel_provider(job)
        except (RunningHubError, LocalEngineError) as exc:
            raise JobConflictError(str(exc)) from exc

    def _discard_locked(self, job_id: str, message: str) -> None:
        """在持有任务锁时先置终态再移除记录，使在途提交/归档立即失效。"""
        job = self._jobs.get(job_id)
        if job is None:
            return
        job.status = "cancelled"
        job.status_message = message
        del self._jobs[job_id]
        self._engine_log_offsets.pop(job_id, None)
        self._local_progress.pop(job_id, None)
        self._local_oom.pop(job_id, None)
        self.logs.remove(job_id)
        self._save_locked()
        self._condition.notify_all()

    @staticmethod
    def is_download_retryable(job: GenerationJob) -> bool:
        """云端已生成但音频没下载下来的任务，可以只重试下载、不重新生成。"""
        if not job.provider_task_id:
            return False
        if job.status == "download_failed":
            return True
        # 兼容旧版本：下载失败曾直接标成 failed，错误前缀为“下载失败”
        return job.status == "failed" and (job.error or "").startswith("下载失败")

    def retry_download(self, song_id: str) -> GenerationJob:
        """把下载失败的任务重新挂回 running，由 worker 重新查询并下载归档。

        不会调用云端提交接口，因此不会重新生成、不会产生新的生成费用。
        """
        with self._condition:
            jobs = [job for job in self._jobs.values() if job.song_id == song_id]
            if not jobs:
                raise JobNotFoundError(song_id)
            job = max(jobs, key=lambda item: item.created_at)
            if not self.is_download_retryable(job):
                raise JobConflictError("当前任务没有可重试的下载结果")
            updated = self._set_status(
                job.id,
                expected=job.status,
                status="running",
                status_message="正在重试下载音频",
                error=None,
                query_failures=0,
            )
            if updated is None:
                raise JobConflictError("任务状态已变化，请刷新后重试")
            self._append_log(job.id, "重试取回音频：不会重新生成，也不会产生新费用")
            return updated

    def purge_failed(self) -> int:
        """批量删除所有 status=failed/download_failed 的任务。返回删除数量。"""
        with self._condition:
            failed_ids = [
                jid
                for jid, job in self._jobs.items()
                if job.status in {"failed", "download_failed"}
            ]
            if not failed_ids:
                return 0
            for jid in failed_ids:
                del self._jobs[jid]
            self._save_locked()
            self._condition.notify_all()
            return len(failed_ids)

    def _next_job(self, provider: str) -> GenerationJob | None:
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.provider == provider]
            for job in jobs:
                if (
                    job.status == "submitting"
                    and _seconds_since(job.updated_at) > SUBMITTING_TIMEOUT
                ):
                    # 提交阶段卡住（如进程在提交后崩溃）：回收为 unknown 并允许继续调度其它任务
                    self._set_status(
                        job.id,
                        expected="submitting",
                        status="unknown",
                        status_message="提交超时，结果未知；请检查任务列表后手动处理",
                    )
            active = [job for job in jobs if job.status == "running"]
            candidates = active or [job for job in jobs if job.status == "queued"]
            if not candidates:
                return None
            return min(
                candidates,
                key=lambda job: (
                    job.created_at,
                    job.batch_index if job.batch_index is not None else 0,
                    job.id,
                ),
            ).model_copy(deep=True)

    def _running_timeout(self, job: GenerationJob) -> float:
        """running 状态允许的最长无进度时长（秒）。"""
        if job.provider == "local":
            duration = float(job.request.duration_seconds or 0.0)
            return max(900.0, duration * 2 + 300)
        return float(MAX_RUNNING_SECONDS)

    def _timed_out(self, job: GenerationJob) -> bool:
        """running 任务长时间无实际进度时标记 failed，避免永久“生成中”。"""
        timeout = self._running_timeout(job)
        if _seconds_since(job.updated_at) <= timeout:
            return False
        self._append_log(
            job.id, f"超过 {int(timeout)} 秒没有进度更新，已按总超时停止等待"
        )
        self._set_status(
            job.id,
            expected="running",
            status="failed",
            status_message="生成超时：长时间没有进度，已停止等待",
            error=f"超过 {int(timeout)} 秒没有进度更新，已停止等待",
        )
        return True

    def run_once(self) -> bool:
        """云端与本机引擎各自独立推进，避免一方长时间生成阻塞另一方。"""
        worked = False
        for provider in ("local", "runninghub"):
            job = self._next_job(provider)
            if job is None:
                continue
            worked = True
            if job.status == "queued":
                self._submit(job)
            elif self._timed_out(job):
                continue
            else:
                self._poll(job)
        return worked

    def _submit(self, job: GenerationJob) -> None:
        if job.provider == "local":
            self._submit_local(job)
            return
        submitting = self._set_status(
            job.id, expected="queued", status="submitting", status_message="正在提交 RunningHub"
        )
        if submitting is None:
            return
        try:
            result = self.client.submit(job.request)
        except UnknownSubmissionError as exc:
            self._set_status(
                job.id,
                expected="submitting",
                status="unknown",
                status_message="提交结果未知，不会自动重新提交",
                error=str(exc),
            )
            return
        except Exception as exc:
            self._set_status(
                job.id,
                expected="submitting",
                status="failed",
                status_message="提交失败",
                error=str(exc),
            )
            return
        self._append_log(job.id, f"已提交 RunningHub，任务号：{result['task_id']}")
        updated = self._set_status(
            job.id,
            expected="submitting",
            status="running",
            provider_task_id=result["task_id"],
            status_message="RunningHub 生成中",
            error=None,
        )
        if updated is None:
            # 提交飞行期间任务/歌曲被删除：立即取消刚创建的云端任务，避免产生无跟踪任务
            self._append_log(job.id, "任务已被删除，正在取消刚提交的云端任务")
            orphan_task_id = result.get("task_id")
            if orphan_task_id:
                try:
                    self.client.cancel(str(orphan_task_id))
                except Exception:
                    logger.exception("无法取消已删除任务的云端提交：%s", orphan_task_id)

    def _submit_local(self, job: GenerationJob) -> None:
        submitting = self._set_status(
            job.id, expected="queued", status="submitting", status_message="正在准备本地引擎"
        )
        if submitting is None:
            return
        gpu = self._gpu_probe_info()
        if gpu is not None and gpu.supported is False:
            self._append_log(job.id, f"本地生成不可用：{gpu.reason}")
            self._set_status(
                job.id,
                expected="submitting",
                status="failed",
                status_message="本机显卡不满足本地生成要求",
                error=gpu.reason,
            )
            return
        if gpu is not None and gpu.resident_allowed is False:
            self._resident_blocked = True
        self._engine_in_use = True
        self._release_when_idle = False
        self._last_local_idle_at = None
        self._engine_log_offsets[job.id] = self.local_engine.log_size()
        self._append_log(job.id, "正在启动本地引擎（首次加载模型需要数分钟）")
        try:
            self.local_engine.start()
            self._set_status(
                job.id,
                expected="submitting",
                status_message="正在启动本地引擎（首次加载模型需要数分钟）",
            )
            self.local_engine.wait_until_ready()
            self._append_log(job.id, "本地引擎已就绪")
            if gpu is not None and gpu.supported is None:
                # 静态探测读不到容量：在真正提交生成前用运行中的机器复核
                total = runtime_total_vram_mib()
                if total is not None and total < MIN_LOCAL_VRAM_MIB:
                    self.local_engine.close()
                    self._engine_in_use = False
                    message = (
                        f"检测到显存约 {total / 1024:.1f} GB，"
                        "低于本地生成所需的 6 GB；请改用云端 RunningHub"
                    )
                    self._append_log(job.id, message)
                    self._set_status(
                        job.id,
                        expected="submitting",
                        status="failed",
                        status_message="本机显卡显存不足，已停止本地生成",
                        error=message,
                    )
                    return
                if total is not None:
                    self._resident_blocked = total < RESIDENT_VRAM_MIB
                    if self._resident_blocked:
                        self._append_log(
                            job.id, "显存低于 8 GB，常驻显存策略不可用，已按定时释放执行"
                        )
                    self._append_log(job.id, f"显存复核通过：约 {total / 1024:.1f} GB")
            self._set_status(
                job.id, expected="submitting", status_message="正在提交本地引擎"
            )
            task_id = self.local_engine.submit(job.request)
            self._append_log(job.id, f"已提交本地引擎，任务号：{task_id}")
        except Exception as exc:
            error_text = str(exc)
            if _OOM_LOG.search(error_text):
                error_text = _OOM_MESSAGE
            self._set_status(
                job.id,
                expected="submitting",
                status="failed",
                status_message="本地生成提交失败",
                error=error_text,
            )
            return
        updated = self._set_status(
            job.id,
            expected="submitting",
            status="running",
            provider_task_id=task_id,
            status_message="本地 YuE2 生成中",
            error=None,
        )
        if updated is None:
            # 提交飞行期间任务/歌曲被删除：立即取消刚创建的本地任务。
            self._append_log(job.id, "任务已被删除，正在取消刚提交的本地任务")
            try:
                self.local_engine.cancel(task_id)
            except Exception:
                logger.exception("无法取消已删除任务的本地提交：%s", task_id)

    @staticmethod
    def _audio_url(results: list[dict]) -> str | None:
        for result in results:
            if result.get("nodeId") == "41" and result.get("url"):
                return str(result["url"])
        return None

    def _archive_if_active(self, job_id: str, audio: bytes) -> bool:
        """在任务锁内确认任务仍存活后归档，避免与删除竞态导致已删歌曲被写回。"""
        with self._condition:
            job = self._jobs.get(job_id)
            if job is None or job.status != "running":
                return False
            self.archive.store(job, audio)
            return True

    def _download_and_archive(
        self, job: GenerationJob, audio_url: str, *, cost_note: str = ""
    ) -> None:
        """在 running 状态下下载并归档；失败时保留 audio_url 供「重试下载」使用。"""
        current = self._set_status(
            job.id,
            expected="running",
            status_message="正在安全下载并归档音频",
            query_failures=0,
        )
        if current is None:
            return
        try:
            audio = self.client.download(audio_url)
        except Exception as exc:
            self._append_log(job.id, f"音频下载失败：{exc}")
            self._set_status(
                job.id,
                expected="running",
                status="download_failed",
                status_message="音频下载失败，可重试下载",
                error=str(exc),
                audio_url=audio_url,
            )
            return
        self._append_log(job.id, f"音频下载完成：{len(audio) / 1024 / 1024:.2f} MB")
        try:
            archived = self._archive_if_active(job.id, audio)
        except Exception as exc:
            self._append_log(job.id, f"音频归档失败：{exc}")
            self._set_status(
                job.id,
                expected="running",
                status="download_failed",
                status_message="音频归档失败，可重试下载",
                error=str(exc),
                audio_url=audio_url,
            )
            return
        if not archived:
            # 归档前任务已被删除：丢弃音频，绝不写回已删歌曲目录
            return
        self._append_log(job.id, "音频已归档，正在排队歌词对齐")
        completed = self._set_status(
            job.id,
            expected="running",
            status="succeeded",
            status_message="生成完成，歌词待对齐" + (f" · {cost_note}" if cost_note else ""),
            progress=100.0,
            error=None,
            audio_url=None,
        )
        if completed is not None and self._on_audio_ready is not None:
            try:
                self._on_audio_ready(job.song_id)
            except Exception:
                # 对齐排队失败不回滚已完成的音频；歌曲仍立即可播放。
                logger.exception("歌词对齐排队失败：%s", job.song_id)

    def _poll(self, job: GenerationJob) -> None:
        if job.provider == "local":
            self._poll_local(job)
            return
        if not job.provider_task_id:
            self._set_status(job.id, status="unknown", error="缺少云端任务号")
            return
        try:
            result = self.client.query(job.provider_task_id)
        except Exception as exc:
            if is_permanent_error(exc):
                if job.audio_url:
                    # 云端任务记录已不可查，但保存的结果地址仍可尝试，避免白白丢掉成品
                    self._download_and_archive(job, job.audio_url)
                    return
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="云端查询失败，任务无法继续",
                    error=runninghub_error_message(str(exc)),
                )
                return
            failures = job.query_failures + 1
            if failures >= MAX_QUERY_RETRIES:
                if job.audio_url:
                    self._download_and_archive(job, job.audio_url)
                    return
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="云端查询连续失败，已停止重试",
                    error=str(exc),
                )
                return
            self._set_status(
                job.id,
                expected="running",
                query_failures=failures,
                status_message=f"查询暂时失败，将自动重试（{failures}/{MAX_QUERY_RETRIES}）：{exc}",
            )
            return
        provider_status = str(result.get("status") or "").upper()
        if provider_status in {
            "SUCCESS",
            "SUCCEEDED",
            "COMPLETED",
            "FINISHED",
            "FAILED",
            "FAILURE",
            "ERROR",
            "CANCELLED",
            "CANCELED",
        } and self.usage_store is not None:
            # 终态记录一次用量：即使音频下载失败，云端费用也已经产生
            try:
                self.usage_store.record_cloud_job(
                    job, result.get("usage"), provider_status=provider_status
                )
            except Exception:
                logger.exception("记录云端用量失败：%s", job.id)
        if provider_status in {"SUCCESS", "SUCCEEDED", "COMPLETED", "FINISHED"}:
            audio_url = self._audio_url(result.get("results") or [])
            if not audio_url:
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="云端完成但没有节点 41 音频",
                    error="未找到节点 41 音频",
                )
                return
            self._download_and_archive(
                job, audio_url, cost_note=usage_note(result.get("usage"))
            )
        elif provider_status in {"FAILED", "FAILURE", "ERROR"}:
            self._set_status(
                job.id,
                expected="running",
                status="failed",
                status_message="RunningHub 生成失败",
                error=runninghub_error_message(
                    result.get("error") or result.get("error_code") or "云端生成失败"
                ),
            )
        elif provider_status in {"CANCELLED", "CANCELED"}:
            self._set_status(
                job.id, expected="running", status="cancelled", status_message="云端任务已取消"
            )
        else:
            self._set_status(
                job.id,
                expected="running",
                status_message=str(result.get("status") or "RunningHub 生成中"),
                query_failures=0,
            )

    def _poll_local(self, job: GenerationJob) -> None:
        if not job.provider_task_id:
            self._set_status(job.id, status="unknown", error="缺少本地任务号")
            return
        self._drain_local_log(job)
        try:
            status = self.local_engine.status(job.provider_task_id)
        except LocalEngineNotFound as exc:
            self._set_status(
                job.id,
                expected="running",
                status="failed",
                status_message="本地引擎中已不存在该任务",
                error=str(exc),
            )
            return
        except Exception as exc:
            exit_code = self.local_engine.process_exit_code()
            if exit_code is not None:
                # 引擎进程已退出，继续重试没有意义，立即失败
                self._local_engine_gone(job, exit_code)
                return
            failures = job.query_failures + 1
            if failures >= MAX_QUERY_RETRIES:
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="本地引擎查询连续失败，已停止重试",
                    error=str(exc),
                )
                return
            self._set_status(
                job.id,
                expected="running",
                query_failures=failures,
                status_message=f"本地引擎暂时无法查询，将自动重试（{failures}/{MAX_QUERY_RETRIES}）：{exc}",
            )
            return
        self._drain_local_log(job)
        if status == "done":
            self._fetch_local_and_archive(job)
        elif status == "failed":
            if job.id in self._local_oom:
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="本地生成显存不足（OOM）",
                    error=_OOM_MESSAGE,
                )
            else:
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="本地引擎生成失败",
                    error="本地引擎报告生成失败，详情见数据目录 logs/yue2-engine.log",
                )
        elif status == "cancelled":
            self._set_status(
                job.id, expected="running", status="cancelled", status_message="本地任务已取消"
            )
        else:
            progress, stage = self._local_progress.get(
                job.id, (job.progress, "生成中")
            )
            self._set_status(
                job.id,
                expected="running",
                status_message=f"本地 YuE2 生成中 · {stage}",
                progress=progress,
                query_failures=0,
            )

    def _drain_local_log(self, job: GenerationJob) -> None:
        """把引擎新输出的进度行并入本任务日志；首次读取只记录当前位置。"""
        offset = self._engine_log_offsets.get(job.id)
        if offset is None:
            self._engine_log_offsets[job.id] = self.local_engine.log_size()
            return
        try:
            text, new_offset = self.local_engine.read_log_since(offset)
        except Exception:
            return
        self._engine_log_offsets[job.id] = new_offset
        lines = []
        for raw in re.split(r"[\r\n]+", text):
            if _ENGINE_LOG_SKIP.match(raw):
                continue
            line = raw.strip()
            if not line or line in {"}", "},"}:
                continue
            lines.append(line)
            parsed = parse_local_progress(line)
            if parsed is not None:
                # 引擎会在阶段切换时重复输出 [Store] Load 等低百分比行，
                # 进度只允许前进，避免前端进度条在 19% → 2% 之间倒退。
                previous = self._local_progress.get(job.id, (0.0, ""))[0]
                self._local_progress[job.id] = (max(previous, parsed[0]), parsed[1])
        if lines:
            self.logs.extend(job.id, [_sanitize_log_line(line) for line in lines])
            for line in lines:
                if job.id not in self._local_oom and _OOM_LOG.search(line):
                    self._local_oom[job.id] = line

    def _local_engine_gone(self, job: GenerationJob, exit_code: int) -> None:
        """引擎进程已退出：立即失败，并把最后的引擎输出写入任务日志。"""
        detail = self.local_engine.log_tail(8)
        if detail.strip("："):
            self._append_log(job.id, f"本地引擎最后输出{detail}")
        if job.id in self._local_oom:
            status_message = "本地生成显存不足（OOM）"
            message = _OOM_MESSAGE
        else:
            status_message = "本地引擎已退出，生成中断"
            message = (
                f"本地引擎已退出（退出码 {exit_code}），本次生成中断；"
                "请重试或改用云端 RunningHub"
            )
        self._append_log(job.id, message)
        self._set_status(
            job.id,
            expected="running",
            status="failed",
            status_message=status_message,
            error=message,
        )

    def _fetch_local_and_archive(self, job: GenerationJob) -> None:
        self._drain_local_log(job)
        current = self._set_status(
            job.id,
            expected="running",
            status_message="正在取回本地生成的音频",
            progress=max(99.0, self._local_progress.get(job.id, (0.0, ""))[0]),
            query_failures=0,
        )
        if current is None:
            return
        try:
            audio = self.local_engine.fetch_audio(job.provider_task_id or "")
        except Exception as exc:
            self._append_log(job.id, f"本地音频取回失败：{exc}")
            exit_code = self.local_engine.process_exit_code()
            if exit_code is not None:
                self._local_engine_gone(job, exit_code)
                return
            self._set_status(
                job.id,
                expected="running",
                status="download_failed",
                status_message="本地音频取回失败，可重试",
                error=str(exc),
            )
            return
        self._append_log(job.id, f"本地音频已取回：{len(audio) / 1024 / 1024:.2f} MB")
        try:
            archived = self._archive_if_active(job.id, audio)
        except Exception as exc:
            self._append_log(job.id, f"本地音频归档失败：{exc}")
            self._set_status(
                job.id,
                expected="running",
                status="download_failed",
                status_message="本地音频归档失败，可重试",
                error=str(exc),
            )
            return
        if not archived:
            return
        self._append_log(job.id, "音频已归档，正在排队歌词对齐")
        completed = self._set_status(
            job.id,
            expected="running",
            status="succeeded",
            status_message="生成完成，歌词待对齐",
            progress=100.0,
            error=None,
            audio_url=None,
        )
        if completed is not None and self._on_audio_ready is not None:
            try:
                self._on_audio_ready(job.song_id)
            except Exception:
                logger.exception("歌词对齐排队失败：%s", job.song_id)

    def start(self) -> None:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._worker, name="generation-jobs", daemon=True)
            self._thread.start()
            self._condition.notify_all()

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
                self.maybe_release_local_engine()
            except Exception:
                # 单个持久化或运行时异常不能杀死恢复线程；下一次循环仍会读取已保存状态。
                logger.exception("生成任务后台线程发生异常，将在下一轮继续")
            with self._condition:
                if not self._stop.is_set():
                    self._condition.wait(self.poll_interval)

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
