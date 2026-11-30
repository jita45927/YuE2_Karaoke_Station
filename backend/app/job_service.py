from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from app.archive import MusicArchive
from app.models import CreateGenerationJobRequest, GenerationJob, GenerationRequest
from app.runninghub_client import (
    RunningHubClient,
    RunningHubError,
    UnknownSubmissionError,
    runninghub_error_message,
)
from app.settings_store import SettingsStore

logger = logging.getLogger(__name__)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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
        poll_interval: float = 2.0,
        on_audio_ready: Callable[[str], None] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.jobs_path = data_dir / "jobs.json"
        self.client = client or RunningHubClient(settings)
        self.archive = MusicArchive(data_dir / "music")
        self.poll_interval = poll_interval
        self._on_audio_ready = on_audio_ready
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._jobs: dict[str, GenerationJob] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load_and_recover()

    def _load_and_recover(self) -> None:
        if self.jobs_path.exists():
            data = json.loads(self.jobs_path.read_text(encoding="utf-8"))
            records = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(records, list):
                raise ValueError("jobs.json 格式无效")
            for record in records:
                job = GenerationJob.model_validate(record)
                self._jobs[job.id] = job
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
                changed = True
            elif job.status == "running" and not job.provider_task_id:
                job.status = "unknown"
                job.status_message = "任务缺少云端任务号，无法恢复查询"
                job.updated_at = utc_now()
                changed = True
        if changed:
            with self._lock:
                self._save_locked()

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

    @staticmethod
    def _new_job(body: CreateGenerationJobRequest) -> GenerationJob:
        now = utc_now()
        request = GenerationRequest.model_validate(body.model_dump(exclude={"request_id"}))
        return GenerationJob(
            id=uuid.uuid4().hex,
            song_id=uuid.uuid4().hex,
            status="queued",
            request_id=body.request_id,
            request=request,
            status_message="等待生成",
            created_at=now,
            updated_at=now,
        )

    def create(self, body: CreateGenerationJobRequest) -> GenerationJob:
        with self._condition:
            if body.request_id:
                existing = next(
                    (job for job in self._jobs.values() if job.request_id == body.request_id), None
                )
                if existing is not None:
                    return existing.model_copy(deep=True)
            job = self._new_job(body)
            self._jobs[job.id] = job
            self._save_locked()
            self._condition.notify_all()
            return job.model_copy(deep=True)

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

    def _set_status(self, job_id: str, expected: str | None = None, **changes) -> GenerationJob | None:
        with self._condition:
            job = self._jobs.get(job_id)
            if job is None or (expected is not None and job.status != expected):
                return None
            for key, value in changes.items():
                setattr(job, key, value)
            job.updated_at = utc_now()
            self._save_locked()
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
        try:
            result = self.client.cancel(job.provider_task_id)
        except RunningHubError as exc:
            raise JobConflictError(str(exc)) from exc
        if not result.get("ok"):
            raise RunningHubError("云端拒绝取消")
        cancelled = self._set_status(
            job_id,
            expected=None,
            status="cancelled",
            status_message="云端取消成功",
        )
        if cancelled is None:
            raise JobConflictError("任务状态已变化，请刷新后重试")
        return cancelled

    def delete(self, job_id: str) -> None:
        """彻底删除一个任务记录（同时清掉 jobs.json 中的条目）。正在运行的任务先 cancel 再删。"""
        with self._condition:
            job = self._jobs.get(job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            if job.status == "running" and job.provider_task_id:
                try:
                    self.client.cancel(job.provider_task_id)
                except Exception:
                    pass
            del self._jobs[job_id]
            self._save_locked()
            self._condition.notify_all()

    def purge_failed(self) -> int:
        """批量删除所有 status=failed 的任务。返回删除数量。"""
        with self._condition:
            failed_ids = [jid for jid, job in self._jobs.items() if job.status == "failed"]
            if not failed_ids:
                return 0
            for jid in failed_ids:
                del self._jobs[jid]
            self._save_locked()
            self._condition.notify_all()
            return len(failed_ids)

    def _next_job(self) -> GenerationJob | None:
        with self._lock:
            active = [job for job in self._jobs.values() if job.status == "running"]
            candidates = active or [job for job in self._jobs.values() if job.status == "queued"]
            if not candidates:
                return None
            return min(candidates, key=lambda job: job.created_at).model_copy(deep=True)

    def run_once(self) -> bool:
        job = self._next_job()
        if job is None:
            return False
        if job.status == "queued":
            self._submit(job)
        elif job.status == "running":
            self._poll(job)
        return True

    def _submit(self, job: GenerationJob) -> None:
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
        self._set_status(
            job.id,
            expected="submitting",
            status="running",
            provider_task_id=result["task_id"],
            status_message="RunningHub 生成中",
            error=None,
        )

    @staticmethod
    def _audio_url(results: list[dict]) -> str | None:
        for result in results:
            if result.get("nodeId") == "41" and result.get("url"):
                return str(result["url"])
        return None

    def _poll(self, job: GenerationJob) -> None:
        if not job.provider_task_id:
            self._set_status(job.id, status="unknown", error="缺少云端任务号")
            return
        try:
            result = self.client.query(job.provider_task_id)
        except Exception as exc:
            self._set_status(
                job.id,
                expected="running",
                status_message=f"查询暂时失败，将自动重试：{exc}",
            )
            return
        provider_status = str(result.get("status") or "").upper()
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
            current = self._set_status(
                job.id, expected="running", status_message="正在安全下载并归档音频"
            )
            if current is None:
                return
            try:
                audio = self.client.download(audio_url)
                if self.get(job.id).status != "running":
                    return
                current = self.get(job.id)
                self.archive.store(current, audio)
            except Exception as exc:
                self._set_status(
                    job.id,
                    expected="running",
                    status="failed",
                    status_message="音频下载或归档失败",
                    error=str(exc),
                )
                return
            completed = self._set_status(
                job.id,
                expected="running",
                status="succeeded",
                status_message="生成完成，歌词待对齐",
                progress=100.0,
                error=None,
            )
            if completed is not None and self._on_audio_ready is not None:
                try:
                    self._on_audio_ready(job.song_id)
                except Exception:
                    # 对齐排队失败不回滚已完成的音频；歌曲仍立即可播放。
                    logger.exception("歌词对齐排队失败：%s", job.song_id)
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
            )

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
            except Exception:
                # 单个持久化或运行时异常不能杀死恢复线程；下一次循环仍会读取已保存状态。
                pass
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
