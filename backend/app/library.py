from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from app.archive import LYRICS_LOCK, MusicArchive, atomic_write_text
from app.job_service import GenerationJobService, JobNotFoundError
from app.lrc import decode_lrc_bytes, parse_lrc, repair_timing_order, serialize_lrc
from app.models import GenerationJob, LyricsState, Song

_SONG_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")

# 单个导入音频的大小上限，避免无上限占用内存/磁盘
MAX_IMPORT_BYTES = 50 * 1024 * 1024


def validate_song_id(song_id: str) -> str:
    if not _SONG_ID.fullmatch(song_id):
        raise HTTPException(status_code=400, detail="非法歌曲 id")
    return song_id


def _timing_value(value: float, label: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise HTTPException(status_code=400, detail=f"{label}必须是有效的非负秒数")
    return number


def _validate_timing_order(lines: list[dict]) -> None:
    previous = -1.0
    for line in lines:
        start = float(line["start_seconds"])
        if start < previous:
            raise HTTPException(status_code=400, detail="调整后歌词时间顺序不合法")
        previous = start


class SongLibrary:
    def __init__(
        self,
        data_dir: Path,
        jobs: GenerationJobService,
        *,
        alignment: object | None = None,
    ) -> None:
        self.music_dir = data_dir / "music"
        self.jobs = jobs
        self.archive = MusicArchive(self.music_dir)
        # 删除时用于取消队列中的歌词对齐任务；允许为空（部分测试不注入）
        self.alignment = alignment
        # 歌词编辑是读改写，必须串行，避免并发请求互相覆盖出倒序时间；
        # 与对齐 worker、助手写歌词共用同一把可重入锁
        self._lrc_lock = LYRICS_LOCK

    def _manifest(self, song_id: str) -> dict | None:
        try:
            target = self.archive.song_dir(song_id)
            manifest = self.archive.read_manifest(target)
        except (OSError, ValueError):
            return None
        return manifest if manifest.get("id") == song_id else None

    @staticmethod
    def _audio_name(manifest: dict) -> str | None:
        name = manifest.get("audio")
        if not isinstance(name, str) or not name or Path(name).name != name:
            return None
        if name.startswith(".") or Path(name).suffix.lower() != ".mp3":
            return None
        return name

    def _audio_path(self, song_id: str, manifest: dict) -> Path | None:
        name = self._audio_name(manifest)
        if name is None:
            return None
        try:
            target = self.archive.song_dir(song_id)
        except ValueError:
            return None
        path = target / name
        return path if path.is_file() else None

    def _song_from_manifest(self, song_id: str, manifest: dict, job: GenerationJob | None = None) -> Song:
        audio = self._audio_path(song_id, manifest)
        title = str(manifest.get("title") or (job.request.title if job else "未命名"))
        created_at = str(manifest.get("created_at") or (job.created_at if job else ""))
        updated_at = str(manifest.get("updated_at") or created_at)
        if job is not None:
            updated_at = job.updated_at
        if audio is None:
            return Song(
                id=song_id,
                title=title,
                status="failed",
                lyrics_status="missing",
                created_at=created_at,
                updated_at=updated_at,
                error="歌曲音频不存在或清单无效",
            )
        lyrics_status = str(manifest.get("lyrics_status") or "pending")
        lrc_path = audio.with_suffix(".lrc")
        lyrics_manifest = manifest.get("lyrics")
        has_lyrics_record = isinstance(lyrics_manifest, dict)
        lyrics_error = (
            str(lyrics_manifest.get("error"))
            if isinstance(lyrics_manifest, dict) and lyrics_manifest.get("error")
            else None
        )
        if lrc_path.is_file():
            if not has_lyrics_record and lyrics_status not in {"estimated", "instrumental"}:
                lyrics_status = "ready"
        elif lyrics_status in {"ready", "estimated", "instrumental"}:
            lyrics_status = "missing"
        if lyrics_status not in {
            "missing", "pending", "processing", "ready", "estimated", "instrumental", "failed"
        }:
            lyrics_status = "pending"
        duration = manifest.get("duration_seconds")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0:
            duration = None
        return Song(
            id=song_id,
            title=title,
            status="ready",
            lyrics_status=lyrics_status,
            duration_seconds=float(duration) if duration is not None else None,
            audio_url=f"/api/songs/{song_id}/audio",
            lyrics_url=f"/api/songs/{song_id}/lyrics" if lrc_path.is_file() else None,
            created_at=created_at,
            updated_at=updated_at,
            error=job.error if job else None,
            lyrics_error=lyrics_error,
        )

    def _song_from_job(self, job: GenerationJob) -> Song:
        if job.status == "succeeded":
            manifest = self._manifest(job.song_id)
            if manifest is not None:
                return self._song_from_manifest(job.song_id, manifest, job)
            return Song(
                id=job.song_id,
                title=job.request.title,
                status="failed",
                lyrics_status="missing",
                created_at=job.created_at,
                updated_at=job.updated_at,
                error="歌曲清单不存在或无效",
            )
        if job.status == "unknown":
            # 提交结果未知既不是“生成中”也不是“失败”，单独暴露给界面避免误导
            return Song(
                id=job.song_id,
                title=job.request.title,
                status="unknown",
                lyrics_status="missing",
                created_at=job.created_at,
                updated_at=job.updated_at,
                error=job.error or job.status_message or "提交结果未知，请核对云端任务",
                progress=job.progress,
                status_message=job.status_message,
            )
        if self.jobs.is_download_retryable(job):
            # 云端已生成、只是音频没下载下来：保留「重试下载」入口，避免重新生成扣费
            return Song(
                id=job.song_id,
                title=job.request.title,
                status="failed",
                lyrics_status="missing",
                created_at=job.created_at,
                updated_at=job.updated_at,
                error=job.error or job.status_message or "音频下载失败，可重试下载",
                can_retry_download=True,
                progress=job.progress,
                status_message=job.status_message,
            )
        active = job.status in {"queued", "submitting", "running"}
        return Song(
            id=job.song_id,
            title=job.request.title,
            status="generating" if active else "failed",
            lyrics_status="pending" if active else "missing",
            created_at=job.created_at,
            updated_at=job.updated_at,
            error=job.error or (None if active else job.status_message),
            progress=job.progress,
            status_message=job.status_message,
        )

    def list(self) -> list[Song]:
        songs: dict[str, Song] = {}
        for job in self.jobs.list():
            songs[job.song_id] = self._song_from_job(job)
        if self.music_dir.is_dir():
            for entry in self.music_dir.iterdir():
                if entry.name in songs or not entry.is_dir() or not _SONG_ID.fullmatch(entry.name):
                    continue
                # 删除中的目录带 .deleting 墓碑，即使 manifest 仍合法也不再收录
                if (entry / ".deleting").exists():
                    continue
                manifest = self._manifest(entry.name)
                if manifest is not None:
                    songs[entry.name] = self._song_from_manifest(entry.name, manifest)
        return sorted(songs.values(), key=lambda song: song.created_at, reverse=True)

    def get(self, song_id: str) -> Song:
        validate_song_id(song_id)
        try:
            candidate = self.jobs.get(song_id)
        except JobNotFoundError:
            candidate = None
        job = candidate if candidate is not None and candidate.song_id == song_id else None
        if job is None:
            job = next((item for item in self.jobs.list() if item.song_id == song_id), None)
        if job is not None:
            return self._song_from_job(job)
        manifest = self._manifest(song_id)
        if manifest is None:
            raise HTTPException(status_code=404, detail="歌曲不存在")
        return self._song_from_manifest(song_id, manifest, job)

    def audio(self, song_id: str, range_header: str | None):
        song = self.get(song_id)
        if song.status != "ready":
            if song.status == "failed":
                raise HTTPException(status_code=409, detail="歌曲生成失败，无法播放")
            if song.status == "unknown":
                raise HTTPException(status_code=409, detail="任务提交结果未知，请先核对云端任务")
            raise HTTPException(status_code=409, detail="歌曲尚未生成完成")
        manifest = self._manifest(song_id)
        path = self._audio_path(song_id, manifest or {})
        if path is None:
            raise HTTPException(status_code=404, detail="音频不存在")
        size = path.stat().st_size
        headers = {"Accept-Ranges": "bytes"}
        if not range_header:
            return FileResponse(path, media_type="audio/mpeg", headers=headers)
        # 多段 Range（含逗号）不在服务端拼接。Starlette 的 FileResponse 会自动把多段
        # Range 转成 multipart 206，这里绕开它，明确忽略 Range 并返回完整 200。
        if "," in range_header:
            def full_chunks():
                with path.open("rb") as audio_file:
                    while True:
                        chunk = audio_file.read(64 * 1024)
                        if not chunk:
                            break
                        yield chunk

            return StreamingResponse(
                full_chunks(),
                status_code=200,
                media_type="audio/mpeg",
                headers={**headers, "Content-Length": str(size)},
            )
        match = _RANGE.fullmatch(range_header.strip())
        if not match:
            raise HTTPException(status_code=416, detail="无效 Range", headers={"Content-Range": f"bytes */{size}"})
        start_text, end_text = match.groups()
        if not start_text and not end_text:
            raise HTTPException(status_code=416, detail="无效 Range", headers={"Content-Range": f"bytes */{size}"})
        if start_text:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
        else:
            suffix = int(end_text)
            if suffix <= 0:
                raise HTTPException(status_code=416, detail="无效 Range", headers={"Content-Range": f"bytes */{size}"})
            start = max(size - suffix, 0)
            end = size - 1
        if start < 0 or start >= size or end < start:
            raise HTTPException(status_code=416, detail="Range 超出文件", headers={"Content-Range": f"bytes */{size}"})
        end = min(end, size - 1)
        length = end - start + 1

        def chunks():
            with path.open("rb") as audio_file:
                audio_file.seek(start)
                remaining = length
                while remaining:
                    chunk = audio_file.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            chunks(),
            status_code=206,
            media_type="audio/mpeg",
            headers={
                **headers,
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Content-Length": str(length),
            },
        )

    def lyrics_state(self, song_id: str) -> LyricsState:
        song = self.get(song_id)
        manifest = self._manifest(song_id) or {}
        details = manifest.get("lyrics")
        details = details if isinstance(details, dict) else {}
        raw_lines = details.get("lines")
        lines = (
            [dict(line) for line in raw_lines if isinstance(line, dict)]
            if isinstance(raw_lines, list)
            else []
        )
        # 历史导入的歌曲只有 .lrc 没有 manifest.lines，按 .lrc 兜底解析，避免歌词面板空白
        if not lines and song.lyrics_status in {"ready", "estimated"}:
            path = self._audio_path(song_id, manifest)
            lrc_path = path.with_suffix(".lrc") if path is not None else None
            if lrc_path is not None and lrc_path.is_file():
                try:
                    lines = parse_lrc(
                        decode_lrc_bytes(lrc_path.read_bytes()), repair_order=True
                    )
                except (OSError, ValueError):
                    lines = []
        # 历史对齐可能留下倒序时间，展示时先修正，避免出现“开始晚于结束”
        repair_timing_order(lines)
        low_confidence = details.get("low_confidence_line_indexes")
        stats = details.get("stats")
        backend = details.get("backend")
        updated_at = details.get("updated_at") or manifest.get("updated_at")
        return LyricsState(
            song_id=song_id,
            status=song.lyrics_status,
            lines=lines,
            low_confidence_line_indexes=low_confidence if isinstance(low_confidence, list) else [],
            stats=stats if isinstance(stats, dict) else None,
            backend=backend if isinstance(backend, dict) else None,
            error=str(details["error"]) if details.get("error") else None,
            updated_at=str(updated_at) if updated_at else None,
        )

    def lyrics(self, song_id: str):
        song = self.get(song_id)
        manifest = self._manifest(song_id)
        path = self._audio_path(song_id, manifest or {})
        lrc_path = path.with_suffix(".lrc") if path is not None else None
        if song.status != "ready" or lrc_path is None or not lrc_path.is_file():
            return JSONResponse(
                status_code=404,
                content={
                    "detail": "同名 LRC 尚未生成",
                    "status": song.lyrics_status,
                    "lyrics_status": song.lyrics_status,
                },
            )
        return FileResponse(lrc_path, media_type="text/plain; charset=utf-8")

    def _editable_lrc(self, song_id: str) -> tuple[Path, dict, list[dict]]:
        song = self.get(song_id)
        manifest = self._manifest(song_id) or {}
        path = self._audio_path(song_id, manifest)
        lrc_path = path.with_suffix(".lrc") if path is not None else None
        if song.status != "ready" or lrc_path is None or not lrc_path.is_file():
            raise HTTPException(status_code=404, detail="该歌曲没有可编辑的 LRC 歌词")
        raw = decode_lrc_bytes(lrc_path.read_bytes())
        try:
            lines = parse_lrc(raw, repair_order=True) if raw.strip() else []
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"歌词文件无法解析：{exc}") from exc
        return lrc_path, manifest, lines

    def _save_lrc(
        self,
        song_id: str,
        lrc_path: Path,
        lines: list[dict],
        manifest: dict,
        *,
        low_confidence_line_indexes: list[int] | None = None,
    ) -> LyricsState:
        atomic_write_text(lrc_path, serialize_lrc(lines))
        updated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        status = str(manifest.get("lyrics_status") or "pending")
        if status not in {"ready", "estimated", "instrumental"}:
            status = "ready"
        details = manifest.get("lyrics") if isinstance(manifest.get("lyrics"), dict) else {}
        self.archive.record_lyrics(
            song_id,
            status,
            updated_at=updated_at,
            lines=lines,
            stats=details.get("stats"),
            backend=details.get("backend"),
            low_confidence_line_indexes=(
                details.get("low_confidence_line_indexes")
                if low_confidence_line_indexes is None
                else low_confidence_line_indexes
            ),
            error=details.get("error"),
            lrc_name=lrc_path.name,
        )
        return self.lyrics_state(song_id)

    @staticmethod
    def _shift_line_indexes(values: object, operation: str, line_index: int) -> list[int]:
        if not isinstance(values, list):
            return []
        result: list[int] = []
        for raw in values:
            if isinstance(raw, bool) or not isinstance(raw, int):
                continue
            if operation == "delete":
                if raw == line_index:
                    continue
                result.append(raw - 1 if raw > line_index else raw)
            else:
                result.append(raw + 1 if raw >= line_index else raw)
        return sorted(set(result))

    def update_lyric_timing(self, song_id: str, line_index: int, start_seconds: float) -> LyricsState:
        """调整 LRC 某一行的开始时间；结束时间由下一行的开始时间自然决定。"""
        with self._lrc_lock:
            lrc_path, manifest, lines = self._editable_lrc(song_id)
            if not 0 <= line_index < len(lines):
                raise HTTPException(status_code=400, detail="歌词行号超出范围")

            value = _timing_value(start_seconds, "开始时间")
            lower = float(lines[line_index - 1]["start_seconds"]) if line_index > 0 else 0.0
            upper = (
                float(lines[line_index + 1]["start_seconds"])
                if line_index + 1 < len(lines)
                else math.inf
            )
            if not lower <= value <= upper:
                raise HTTPException(status_code=400, detail="开始时间必须位于上一行与下一行之间")
            lines[line_index]["start_seconds"] = round(value, 3)
            _validate_timing_order(lines)
            return self._save_lrc(song_id, lrc_path, lines, manifest)

    def update_lyric_text(self, song_id: str, line_index: int, text: str) -> LyricsState:
        """修改 LRC 某一行的歌词文本，时间戳保持不变。仅写入 .lrc，不改原始歌词。"""
        with self._lrc_lock:
            lrc_path, manifest, lines = self._editable_lrc(song_id)
            if not 0 <= line_index < len(lines):
                raise HTTPException(status_code=400, detail="歌词行号超出范围")
            value = text.strip()
            if "\n" in value or "\r" in value:
                raise HTTPException(status_code=400, detail="歌词行不能包含换行")
            lines[line_index]["text"] = value
            lines[line_index]["estimated"] = value.startswith("【估算】")
            return self._save_lrc(song_id, lrc_path, lines, manifest)

    def delete_lyric_line(self, song_id: str, line_index: int) -> LyricsState:
        """从 .lrc 删除一句歌词。只影响当前 LRC 与面板，原始歌词数据保持不变。"""
        with self._lrc_lock:
            lrc_path, manifest, lines = self._editable_lrc(song_id)
            if not 0 <= line_index < len(lines):
                raise HTTPException(status_code=400, detail="歌词行号超出范围")
            details = manifest.get("lyrics") if isinstance(manifest.get("lyrics"), dict) else {}
            low = self._shift_line_indexes(
                details.get("low_confidence_line_indexes"), "delete", line_index
            )
            lines.pop(line_index)
            return self._save_lrc(
                song_id, lrc_path, lines, manifest, low_confidence_line_indexes=low
            )

    def insert_lyric_line(self, song_id: str, after_index: int, text: str) -> LyricsState:
        """在 .lrc 指定行后插入一句；after_index=-1 插到第一句之前。只影响当前 LRC。"""
        with self._lrc_lock:
            lrc_path, manifest, lines = self._editable_lrc(song_id)
            if after_index < -1 or after_index >= len(lines):
                raise HTTPException(status_code=400, detail="插入位置超出范围")
            value = text.strip()
            if not value or "\n" in value or "\r" in value:
                raise HTTPException(status_code=400, detail="歌词内容不能为空且不能包含换行")
            position = after_index + 1
            start = (
                round(float(lines[after_index]["start_seconds"]) + 0.5, 3)
                if after_index >= 0
                else 0.0
            )
            lines.insert(
                position,
                {
                    "start_seconds": start,
                    "text": value,
                    "estimated": value.startswith("【估算】"),
                    "confidence": None,
                },
            )
            for index in range(position + 1, len(lines)):
                minimum = round(float(lines[index - 1]["start_seconds"]) + 0.5, 3)
                if float(lines[index]["start_seconds"]) < minimum:
                    lines[index]["start_seconds"] = minimum
            _validate_timing_order(lines)
            details = manifest.get("lyrics") if isinstance(manifest.get("lyrics"), dict) else {}
            low = self._shift_line_indexes(
                details.get("low_confidence_line_indexes"), "insert", position
            )
            return self._save_lrc(
                song_id, lrc_path, lines, manifest, low_confidence_line_indexes=low
            )

    def delete(self, song_id: str) -> None:
        """删除一首歌：先取消并移除关联任务（阻断在途提交/归档），再删本地音频目录。"""
        validate_song_id(song_id)
        has_job = any(job.song_id == song_id for job in self.jobs.list())
        try:
            has_dir = self.archive.song_dir(song_id).is_dir()
        except ValueError:
            has_dir = False
        if not has_job and not has_dir:
            raise HTTPException(status_code=404, detail="歌曲不存在")
        # 必须先删任务再删文件：worker 在任务锁内确认任务存活后才归档，已删歌曲不会复活
        self.jobs.delete_song_jobs(song_id)
        # 同步取消歌词对齐队列中的任务，避免对齐结束后把已删除歌曲写回来
        if self.alignment is not None:
            self.alignment.forget(song_id)
        self.archive.remove(song_id)

    def import_song(
        self,
        *,
        title: str,
        audio_bytes: bytes,
        lrc_bytes: bytes | None = None,
    ) -> Song:
        """导入外部 MP3，可选 LRC 歌词。返回 Song 对象。"""
        import uuid
        from datetime import datetime, timezone

        if not audio_bytes:
            raise HTTPException(status_code=400, detail="音频文件为空")
        if len(audio_bytes) > MAX_IMPORT_BYTES:
            raise HTTPException(status_code=413, detail="音频文件超过 50 MB 上限")
        if len(audio_bytes) < 64:
            raise HTTPException(status_code=400, detail="音频文件过小")
        song_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        # 前端会把用户标题与文件名混传：去掉首尾空白与残留的 .mp3 扩展名，
        # 避免落盘出现「歌名.mp3.mp3」，也避免标题为空
        clean_title = (title or "").strip()
        if clean_title.lower().endswith(".mp3"):
            clean_title = clean_title[:-4].strip()
        clean_title = clean_title or "未命名"
        manifest = self.archive.import_audio(
            song_id, clean_title, audio_bytes, lrc_bytes=lrc_bytes
        )
        return self._song_from_manifest(song_id, manifest)
