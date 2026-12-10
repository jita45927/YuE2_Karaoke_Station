import hmac
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ValidationError


class ImportSongPayload(BaseModel):
    title: str
    audio_path: str
    lrc_path: str | None = None


class ExportPayload(BaseModel):
    target_path: str


class AssistantProposalRequest(BaseModel):
    proposal: dict
    conversation_id: str | None = None
    tool_call_id: str | None = None


class BatchProposalItem(BaseModel):
    proposal: dict
    conversation_id: str | None = None
    tool_call_id: str | None = None


class AssistantBatchRequest(BaseModel):
    batch_id: str | None = None
    items: list[BatchProposalItem]


from app.aligner_bridge import cuda_available
from app.gpu import probe_gpu
from app.alignment_service import LyricsAlignmentService
from app.alignment_setup import AlignmentSetupService
from app.assistant_service import (
    AssistantChatRequest,
    AssistantError,
    AssistantService,
    ConversationCreateRequest,
    ConversationNotFoundError,
)
from app.job_service import GenerationJobService, JobConflictError, JobNotFoundError
from app.library import MAX_IMPORT_BYTES, SongLibrary
from app.models import (
    CreateGenerationJobRequest,
    GenerationJob,
    LyricLineInsert,
    LyricTextUpdate,
    LyricTimingUpdate,
    LyricsState,
    Song,
    UsagePeriod,
    UsageStatsResponse,
)
from app.runninghub_client import RunningHubClient, RunningHubError
from app.settings_store import ServiceSettings, SettingsStore, SettingsUpdate
from app.system_monitor import system_stats
from app.usage_store import UsageStore
from app.yue2_engine import ModelDownloader, Yue2Engine


class HealthResponse(BaseModel):
    status: str = "ok"
    service: str = "karaoke-backend"
    version: str = ""
    nonce: str = ""


# 与根 package.json 保持同步，供主进程排查旧版/孤儿后端。
BACKEND_VERSION = "1.0.0-dev.3"


def _folder_relative(path: Path) -> str:
    """相对用户主目录展示路径；无法相对时只给目录名，避免暴露完整绝对路径。"""
    try:
        return str(path.relative_to(Path.home()))
    except ValueError:
        return path.name


def _hardware_view(gpu) -> dict:
    """引擎状态只暴露能力标记，不返回具体显卡型号与显存数值。"""
    if gpu.supported is None:
        reason = "无法读取显卡显存的可靠容量，首次本地生成时会再复核"
    elif gpu.supported is False:
        reason = "未检测到满足本地生成要求的独立显卡，请改用云端 RunningHub"
    elif gpu.resident_allowed is False:
        reason = "显卡满足本地生成要求，但不支持常驻显存"
    else:
        reason = "显卡满足本地生成要求"
    return {
        "supported": gpu.supported,
        "resident_allowed": gpu.resident_allowed,
        "source": gpu.source,
        "name": "GPU" if gpu.name else None,
        "total_mib": None,
        "reason": reason,
    }


# 歌词文件上限，防止用超大 LRC 拖垮导入流程
MAX_LRC_BYTES = 2 * 1024 * 1024
# multipart 表单除音频外的边界/字段开销，内容超长时留给后续分块校验兜底
IMPORT_MULTIPART_OVERHEAD_BYTES = 2 * 1024 * 1024
# 允许的浏览器来源：Electron 打包页（null）与本机开发端口
LOCAL_ORIGIN = re.compile(r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$")

# 导入请求必须豁免 JSON 校验，它使用 multipart/form-data
MULTIPART_EXEMPT_PATHS = {"/api/songs/import"}
STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


async def _read_upload_limited(upload: UploadFile, limit: int, message: str) -> bytes:
    """分块读取上传内容，累计超过上限立即 413，避免一次性读入超大文件。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail=message)
        chunks.append(chunk)
    return b"".join(chunks)


class AlignmentDeviceUpdate(BaseModel):
    device: Literal["cpu", "cuda"]


def create_app(
    settings_store: SettingsStore | None = None,
    *,
    data_dir: Path | None = None,
    job_service: GenerationJobService | None = None,
    runninghub_client: RunningHubClient | None = None,
    local_engine: Yue2Engine | None = None,
    model_downloader: ModelDownloader | None = None,
    alignment_service: LyricsAlignmentService | None = None,
    alignment_setup_service: AlignmentSetupService | None = None,
    assistant_service: AssistantService | None = None,
    usage_store: UsageStore | None = None,
    auto_setup: bool = False,
) -> FastAPI:
    data_dir = data_dir or Path(
        os.getenv(
            "KARAOKE_DATA_DIR",
            Path(__file__).resolve().parents[2] / "data",
        )
    )
    store = settings_store or SettingsStore(data_dir / "settings.json")
    usage = usage_store or UsageStore(data_dir / "usage")
    local = local_engine or Yue2Engine(
        data_dir / "models" / "yue2",
        log_path=data_dir / "logs" / "yue2-engine.log",
        variant=store.local_model_variant(),
    )
    downloader = model_downloader or ModelDownloader(
        local.model_dir, variant=store.local_model_variant()
    )
    jobs = job_service or GenerationJobService(
        data_dir, store, runninghub_client, local_engine=local
    )
    jobs.usage_store = usage
    setup = alignment_setup_service or AlignmentSetupService(
        data_dir,
        model_size_provider=store.alignment_model,
    )

    def alignment_device() -> str:
        """auto 跟随本机 CUDA 可用性；显式 CUDA 在不可用时退回 CPU。"""
        preference = store.alignment_device()
        if preference == "cpu":
            return "cpu"
        return "cuda" if cuda_available() else "cpu"

    def alignment_ready() -> bool:
        """环境就绪且所选识别模型已完整下载；切换模型后自动等待下载完成。"""
        return setup.is_ready() and setup.selected_model_ready()

    alignment = alignment_service or LyricsAlignmentService(
        data_dir,
        readiness_gate=alignment_ready if auto_setup else None,
        device_provider=alignment_device,
        model_provider=store.alignment_model,
    )
    jobs.set_on_audio_ready(alignment.enqueue)
    library = SongLibrary(data_dir, jobs, alignment=alignment)
    assistant = assistant_service or AssistantService(
        data_dir, store, jobs, library, alignment=alignment
    )
    assistant.usage_store = usage

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if auto_setup:
            setup.start()
        if store.generation_engine() == "local" and local.installed:
            # 已选本地引擎但模型不完整时，启动即续传下载。
            downloader.ensure()
        alignment.start()
        jobs.start()
        try:
            yield
        finally:
            jobs.close()
            downloader.close()
            local.close()
            alignment.close()
            setup.close()

    application = FastAPI(
        title="YuE2 Karaoke Station Local API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.job_service = jobs
    application.state.song_library = library
    application.state.lyrics_alignment = alignment
    application.state.alignment_setup = setup
    application.state.assistant_service = assistant
    application.state.local_engine = local
    application.state.model_downloader = downloader
    application.state.usage_store = usage

    api_token = os.getenv("KARAOKE_API_TOKEN", "").strip()

    @application.middleware("http")
    async def require_api_token(request: Request, call_next):
        """打包态 sidecar 鉴权：配置了令牌时，除健康检查外的 /api/* 必须携带令牌。"""
        if not api_token or request.method == "OPTIONS" or request.url.path == "/api/health":
            return await call_next(request)
        if request.url.path == "/api" or request.url.path.startswith("/api/"):
            provided = (
                request.headers.get("X-Karaoke-Token")
                or request.query_params.get("token")
                or ""
            )
            if not hmac.compare_digest(provided, api_token):
                detail = "缺少本机访问令牌" if not provided else "本机访问令牌无效"
                return JSONResponse(status_code=401, content={"detail": detail})
        return await call_next(request)

    @application.middleware("http")
    async def guard_state_changing_requests(request: Request, call_next):
        """跨站简单请求防护：校验 Origin，并要求状态变更请求使用 JSON。

        浏览器对没有 body 的 POST/DELETE 按“简单请求”发送，不会触发预检；
        强制 JSON Content-Type 可让跨站请求先过 CORS，再校验来源。
        """
        path = request.url.path
        if request.method not in STATE_CHANGING_METHODS:
            return await call_next(request)
        if path != "/api" and not path.startswith("/api/"):
            return await call_next(request)

        origin = request.headers.get("origin")
        if origin and origin != "null" and not LOCAL_ORIGIN.fullmatch(origin):
            return JSONResponse(
                status_code=403, content={"detail": "拒绝来自其他站点的请求"}
            )

        if path not in MULTIPART_EXEMPT_PATHS:
            content_type = (
                request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            )
            if content_type != "application/json":
                return JSONResponse(
                    status_code=415,
                    content={"detail": "状态变更请求必须使用 application/json"},
                )
        return await call_next(request)

    application.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )
    application.add_middleware(
        CORSMiddleware,
        # null 供 file:// 打包页面使用；本地开发允许任意端口（5173/5175 等）
        allow_origins=["null"],
        allow_origin_regex=r"^http://(127\.0\.0\.1|localhost):\d+$",
        allow_credentials=False,
        allow_methods=["GET", "PUT", "PATCH", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Range", "X-Karaoke-Token"],
        expose_headers=["Accept-Ranges", "Content-Range", "Content-Length", "X-Conversation-Id"],
    )

    @application.get("/api/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(
            version=BACKEND_VERSION,
            nonce=os.getenv("KARAOKE_HEALTH_NONCE", "").strip(),
        )

    @application.get("/api/system/stats")
    def get_system_stats() -> dict:
        return system_stats()

    @application.get("/api/alignment/setup")
    def get_alignment_setup() -> dict:
        return setup.snapshot()

    @application.post("/api/alignment/setup/retry")
    def retry_alignment_setup() -> dict:
        return setup.retry()

    @application.get("/api/alignment/device")
    def get_alignment_device() -> dict:
        preference = store.alignment_device()
        available = cuda_available()
        return {
            "cuda_available": available,
            "device": alignment_device(),
            "preference": preference,
        }

    @application.put("/api/alignment/device")
    def put_alignment_device(body: AlignmentDeviceUpdate) -> dict:
        available = cuda_available()
        if body.device == "cuda" and not available:
            raise HTTPException(
                status_code=409,
                detail="当前环境未检测到可用 CUDA，无法启用 GPU 模式",
            )
        store.set_alignment_device(body.device)
        return {
            "cuda_available": available,
            "device": body.device,
            "preference": store.alignment_device(),
        }

    @application.get("/api/settings", response_model=ServiceSettings)
    def get_settings() -> ServiceSettings:
        return store.get_public()

    @application.get("/api/usage/stats", response_model=UsageStatsResponse)
    def get_usage_stats(period: UsagePeriod = "week") -> UsageStatsResponse:
        return UsageStatsResponse(**usage.stats(period))

    @application.put("/api/settings", response_model=ServiceSettings)
    def put_settings(patch: SettingsUpdate) -> ServiceSettings:
        gpu = None
        if patch.generation_engine == "local" or patch.vram_policy == "resident":
            gpu = probe_gpu()
        if patch.generation_engine == "local" and gpu is not None and gpu.supported is False:
            raise HTTPException(status_code=400, detail=gpu.reason)
        if (
            patch.vram_policy == "resident"
            and gpu is not None
            and gpu.resident_allowed is False
        ):
            raise HTTPException(
                status_code=400,
                detail="本机显存低于 8 GB，无法使用常驻显存策略；请选择定时释放或生成后释放",
            )
        previous_model = store.alignment_model()
        previous_variant = store.local_model_variant()
        try:
            updated = store.update(patch)
        except ValidationError as exc:
            detail = "服务设置不合法"
            for error in exc.errors():
                message = str(error.get("msg") or "")
                if message.startswith("Value error, "):
                    message = message[len("Value error, "):]
                if message:
                    detail = message
                    break
            raise HTTPException(status_code=422, detail=detail) from exc
        if updated.alignment_model_size != previous_model:
            # 只在用户选中新模型后下载该模型，其余模型不预下载
            setup.prepare_model(updated.alignment_model_size)
        if updated.local_model_variant != previous_variant:
            # 旧引擎进程仍加载着旧权重：切规格后先停止，等新文件就绪再按新规格启动
            switch_variant = getattr(local, "set_variant", None)
            if switch_variant is not None:
                switch_variant(updated.local_model_variant)
            switch_download = getattr(downloader, "set_variant", None)
            if switch_download is not None:
                switch_download(updated.local_model_variant)
        if updated.generation_engine == "local":
            # 切换到本地引擎后自动准备模型；已就绪时立即返回。
            if local.installed:
                downloader.ensure()
            jobs.cancel_pending_release()
        else:
            downloader.cancel()
            # 切回云端后不必再占着本地显存：空闲立即释放，生成中则等结束
            jobs.request_local_engine_release()
        if updated.local_model_variant != previous_variant:
            # 必须放在 cancel_pending_release 之后：否则“取消待释放”会抵消本次释放请求
            jobs.request_local_engine_release()
        return updated

    @application.get("/api/generation/engine")
    def get_generation_engine() -> dict:
        return {
            "selected": store.generation_engine(),
            "local": local.snapshot(downloader),
            "hardware": _hardware_view(probe_gpu()),
        }

    @application.post("/api/generation/engine/release")
    def release_local_engine() -> dict:
        """手动释放本地引擎显存；生成中会改为任务结束后自动释放。"""
        return jobs.release_local_engine()

    @application.post("/api/generation/engine/models/download")
    def download_local_models() -> dict:
        gpu = probe_gpu()
        if gpu.supported is False:
            raise HTTPException(status_code=400, detail=gpu.reason)
        if local.installed:
            downloader.ensure()
        return {
            "selected": store.generation_engine(),
            "local": local.snapshot(downloader),
            "hardware": _hardware_view(gpu),
        }

    @application.post("/api/generation/jobs", response_model=GenerationJob)
    def create_generation_job(body: CreateGenerationJobRequest) -> GenerationJob:
        try:
            return jobs.create(body)
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.get("/api/generation/jobs", response_model=list[GenerationJob])
    def list_generation_jobs() -> list[GenerationJob]:
        return jobs.list()

    @application.get("/api/generation/jobs/{job_id}", response_model=GenerationJob)
    def get_generation_job(job_id: str) -> GenerationJob:
        try:
            return jobs.get(job_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc

    @application.get("/api/generation/jobs/{job_id}/logs")
    def get_generation_job_logs(job_id: str, after: int = 0, limit: int = 300) -> dict:
        try:
            job = jobs.get(job_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc
        payload = jobs.logs.tail(job_id, after=after, limit=limit)
        payload.update({"job_id": job.id, "provider": job.provider, "status": job.status})
        return payload

    @application.post("/api/generation/jobs/{job_id}/cancel", response_model=GenerationJob)
    def cancel_generation_job(job_id: str) -> GenerationJob:
        try:
            return jobs.cancel(job_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail="生成任务不存在") from exc
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RunningHubError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @application.post("/api/generation/jobs/purge-failed")
    def purge_failed_jobs() -> dict:
        """批量删除所有 failed/download_failed 任务。同时清掉关联的音频文件。"""
        song_ids = {
            job.song_id for job in jobs.list() if job.status in {"failed", "download_failed"}
        }
        removed_count = jobs.purge_failed()
        for song_id in song_ids:
            try:
                library.delete(song_id)
            except Exception:
                pass
        return {"ok": True, "removed_jobs": removed_count}

    @application.post("/api/songs/{song_id}/regenerate", response_model=GenerationJob)
    def regenerate_song(song_id: str) -> GenerationJob:
        """同参数换新种子重新生成，新版本歌名自动追加编号；仅支持由生成任务产出的歌曲。"""
        try:
            return jobs.regenerate(song_id)
        except JobNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail="这首歌没有可重用的生成参数（例如导入歌曲），无法重新生成",
            ) from exc
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.post("/api/songs/{song_id}/retry-download", response_model=GenerationJob)
    def retry_song_download(song_id: str) -> GenerationJob:
        """云端已生成但音频下载失败时，只重试下载归档，不重新生成、不额外扣费。"""
        try:
            return jobs.retry_download(song_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail="歌曲没有可重试的生成任务") from exc
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @application.delete("/api/songs/{song_id}")
    def delete_song(song_id: str) -> dict:
        try:
            library.delete(song_id)
        except HTTPException:
            raise
        except (JobConflictError, RunningHubError) as exc:
            raise HTTPException(status_code=409, detail=f"删除失败：{exc}") from exc
        return {"ok": True, "song_id": song_id}

    @application.post("/api/songs/import", response_model=Song)
    async def import_song(
        request: Request,
        title: str = Form(""),
        audio: UploadFile = File(...),
        lrc: UploadFile | None = None,
    ) -> Song:
        """从外部 MP3 文件导入歌曲，可选 LRC 歌词。multipart/form-data。"""
        content_type = (audio.content_type or "").lower()
        if content_type and "mpeg" not in content_type and "mp3" not in content_type and "audio" not in content_type:
            raise HTTPException(status_code=400, detail="只支持 MP3 音频文件")
        declared_length = request.headers.get("content-length")
        if declared_length:
            try:
                declared = int(declared_length)
            except ValueError:
                declared = None
            if declared is not None and declared > (
                MAX_IMPORT_BYTES + IMPORT_MULTIPART_OVERHEAD_BYTES
            ):
                raise HTTPException(status_code=413, detail="音频文件超过 50 MB 上限")
        audio_bytes = await _read_upload_limited(
            audio, MAX_IMPORT_BYTES, "音频文件超过 50 MB 上限"
        )
        if not audio_bytes:
            raise HTTPException(status_code=400, detail="音频文件为空")
        lrc_bytes = None
        if lrc is not None:
            lrc_bytes = (
                await _read_upload_limited(
                    lrc, MAX_LRC_BYTES, "LRC 歌词文件超过 2 MB 上限"
                )
            ) or None
        return library.import_song(
            title=title or audio.filename or "未命名",
            audio_bytes=audio_bytes,
            lrc_bytes=lrc_bytes,
        )

    @application.get("/api/songs/folder")
    def get_songs_folder() -> dict:
        folder = library.archive.music_dir.resolve()
        return {
            "ok": True,
            # folder 为历史字段，path 为当前前端读取字段，均保留以兼容旧客户端
            "folder": str(folder),
            "path": str(folder),
            "folder_relative": _folder_relative(folder),
            "exists": folder.is_dir(),
        }

    @application.post("/api/songs/folder/open")
    def open_songs_folder() -> dict:
        import subprocess
        import sys

        folder = library.archive.music_dir.resolve()
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"无法打开文件夹: {exc}") from exc
        return {"ok": True, "path": str(folder)}

    @application.post("/api/songs/export")
    def export_songs() -> dict:
        """弹出 Windows 原生文件夹选择对话框，用户点选后平铺导出所有 ready 歌曲的 mp3 + lrc。
        不建子文件夹，不拷 manifest.json，重名自动加 (1)(2)。
        """
        import re
        import shutil
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        target_str = filedialog.askdirectory(
            title="选择导出目标文件夹",
            mustexist=False,
        )
        root.destroy()

        if not target_str:
            return {"ok": False, "cancelled": True, "exported": 0, "target": ""}

        target = Path(target_str).resolve()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"无法创建目标目录: {exc}") from exc

        songs_list = library.list()
        exported = 0
        skipped = 0
        total_bytes = 0
        errors: list[str] = []

        name_counter: dict[str, int] = {}  # stem -> next (N) to append

        def _unique_dst(dst_dir: Path, filename: str) -> Path:
            """在 dst_dir 中为 filename 找到一个不冲突的名字。

            例：title.mp3 已存在 → title (1).mp3；又冲突 → title (2).mp3
            同名但大小相同的已被识别为同一文件，跳过（由调用方处理）。
            """
            candidate = dst_dir / filename
            if not candidate.exists():
                return candidate
            stem = candidate.stem
            suffix = candidate.suffix
            count = name_counter.get(stem, 0) + 1
            # 避免叠加：title (1) (2).mp3 —— 如果 stem 已带 (N)，从原 stem 开始
            stem_base = re.sub(r"\s*\(\d+\)$", "", stem)
            count = max(count, 1)
            while True:
                candidate = dst_dir / f"{stem_base} ({count}){suffix}"
                if not candidate.exists():
                    name_counter[stem_base] = count + 1
                    return candidate
                count += 1

        for song in songs_list:
            if song.status != "ready":
                skipped += 1
                continue
            src_dir = library.archive.song_dir(song.id)
            if not src_dir.is_dir():
                skipped += 1
                continue
            for pattern in ("*.mp3", "*.lrc"):
                for src_file in src_dir.glob(pattern):
                    dst_file = target / src_file.name
                    if dst_file.exists() and dst_file.stat().st_size == src_file.stat().st_size:
                        continue  # 已存在且相同，跳过
                    if dst_file.exists():
                        dst_file = _unique_dst(target, src_file.name)
                    shutil.copy2(src_file, dst_file)
                    total_bytes += src_file.stat().st_size
            exported += 1

        return {
            "ok": True,
            "exported": exported,
            "skipped": skipped,
            "total_bytes": total_bytes,
            "target": str(target),
            "errors": errors,
        }

    @application.get("/api/songs", response_model=list[Song])
    def list_songs() -> list[Song]:
        return library.list()

    @application.get("/api/songs/{song_id}", response_model=Song)
    def get_song(song_id: str) -> Song:
        return library.get(song_id)

    @application.get("/api/songs/{song_id}/audio")
    def get_song_audio(song_id: str, range: str | None = Header(default=None)):
        return library.audio(song_id, range)

    @application.get("/api/songs/{song_id}/lyrics/state", response_model=LyricsState)
    def get_song_lyrics_state(song_id: str) -> LyricsState:
        return library.lyrics_state(song_id)

    @application.get("/api/songs/{song_id}/lyrics")
    def get_song_lyrics(song_id: str):
        return library.lyrics(song_id)

    @application.patch("/api/songs/{song_id}/lyrics/timing", response_model=LyricsState)
    def update_song_lyric_timing(song_id: str, payload: LyricTimingUpdate) -> LyricsState:
        return library.update_lyric_timing(song_id, payload.line_index, payload.start_seconds)

    @application.patch("/api/songs/{song_id}/lyrics/text", response_model=LyricsState)
    def update_song_lyric_text(song_id: str, payload: LyricTextUpdate) -> LyricsState:
        return library.update_lyric_text(song_id, payload.line_index, payload.text)

    @application.delete("/api/songs/{song_id}/lyrics/lines/{line_index}", response_model=LyricsState)
    def delete_song_lyric_line(song_id: str, line_index: int) -> LyricsState:
        if line_index < 0:
            raise HTTPException(status_code=400, detail="歌词行号超出范围")
        return library.delete_lyric_line(song_id, line_index)

    @application.post("/api/songs/{song_id}/lyrics/lines", response_model=LyricsState)
    def insert_song_lyric_line(song_id: str, payload: LyricLineInsert) -> LyricsState:
        return library.insert_lyric_line(song_id, payload.after_index, payload.text)

    @application.post("/api/songs/{song_id}/lyrics/retry")
    def retry_song_lyrics(song_id: str) -> dict:
        try:
            queued = alignment.retry(song_id)
        except (OSError, ValueError, JobNotFoundError) as exc:
            raise HTTPException(status_code=404, detail="歌曲不存在或歌词文件不可用") from exc
        return {"ok": True, "queued": queued}

    @application.get("/api/assistant/conversations")
    def list_assistant_conversations() -> dict:
        return {"conversations": assistant.conversations.list()}

    @application.post("/api/assistant/conversations")
    def create_assistant_conversation(body: ConversationCreateRequest | None = None) -> dict:
        return assistant.conversations.create(body.title if body else "")

    @application.get("/api/assistant/conversations/{conversation_id}")
    def get_assistant_conversation(conversation_id: str) -> dict:
        conversation = assistant.conversations.get(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return conversation

    @application.get("/api/assistant/conversations/{conversation_id}/memory")
    def get_assistant_memory(conversation_id: str) -> dict:
        try:
            return assistant.conversations.get_memory(conversation_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="会话不存在") from exc

    @application.delete("/api/assistant/conversations/{conversation_id}/memory")
    def clear_assistant_memory(conversation_id: str) -> dict:
        ok = assistant.conversations.clear_memory(conversation_id)
        if not ok:
            raise HTTPException(status_code=404, detail="会话不存在")
        return {"ok": True, "conversation_id": conversation_id}

    @application.delete("/api/assistant/conversations/{conversation_id}")
    def delete_assistant_conversation(conversation_id: str) -> dict:
        ok = assistant.conversations.delete(conversation_id)
        if not ok:
            raise HTTPException(status_code=404, detail="会话不存在")
        return {"ok": True, "id": conversation_id}

    @application.delete("/api/assistant/conversations")
    def delete_all_assistant_conversations() -> dict:
        count = assistant.conversations.delete_all()
        return {"ok": True, "deleted": count}

    @application.post("/api/assistant/chat")
    def assistant_chat(body: AssistantChatRequest) -> StreamingResponse:
        try:
            prepared = assistant.prepare(body)
        except ConversationNotFoundError as exc:
            raise HTTPException(status_code=404, detail="会话不存在") from exc
        except AssistantError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def events():
            for event in assistant.stream(prepared):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Conversation-Id": prepared.conversation_id,
            },
        )

    @application.post("/api/assistant/generate", response_model=GenerationJob)
    def submit_assistant_proposal(body: AssistantProposalRequest) -> GenerationJob:
        """用户在对话里点击「开始生成」后，按提案参数真正登记生成任务。

        与 generate_music 工具共用同一套参数校验 + 歌词来源自审；此处不再经过大模型，
        只有用户的按钮点击能触发。
        """
        try:
            return assistant.submit_generation_proposal(
                body.proposal,
                conversation_id=body.conversation_id,
                tool_call_id=body.tool_call_id,
            )
        except AssistantError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JobNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="源歌曲没有可重用的生成记录，无法重新生成"
            ) from exc

    @application.post("/api/generation/batches")
    def submit_generation_batch(body: AssistantBatchRequest) -> dict:
        """批量登记生成任务：先校验全部提案，任一不合法则不创建任何任务。"""
        try:
            batch_id, results = assistant.submit_generation_batch(
                [item.model_dump() for item in body.items],
                body.batch_id,
            )
        except AssistantError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except JobConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JobNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail="源歌曲没有可重用的生成记录，无法重新生成"
            ) from exc
        return {
            "batch_id": batch_id,
            "items": [
                {"tool_call_id": tool_call_id, "job": job}
                for tool_call_id, job in results
            ],
        }

    @application.post("/api/generation/batches/{batch_id}/cancel")
    def cancel_generation_batch(batch_id: str) -> dict:
        """取消批次中仍在排队的任务；运行中的任务需单独取消。"""
        return {"batch_id": batch_id, "jobs": jobs.cancel_pending_batch(batch_id)}

    return application


app = create_app(auto_setup=True)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.getenv("KARAOKE_BACKEND_PORT", "8765")),
    )
