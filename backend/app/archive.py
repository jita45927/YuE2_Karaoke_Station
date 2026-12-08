from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

from app.lrc import decode_lrc_bytes, parse_lrc, serialize_lrc
from app.models import GenerationJob

logger = logging.getLogger(__name__)

# 歌词写入（.lrc + manifest.lyrics）是读改写，API 编辑、对齐 worker 与助手必须共享同一把锁
LYRICS_LOCK = threading.RLock()

_NAME_STRIP = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {
    f"{prefix}{index}" for prefix in ("com", "lpt") for index in range(1, 10)
}
_MP3_BITRATES = {
    1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MP3_RATES = {
    3: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    0: (11025, 12000, 8000),
}


def file_stem(title: str) -> str:
    stem = re.sub(r"\s+", " ", _NAME_STRIP.sub("", title)).strip().strip(".")
    stem = stem[:60].strip().strip(".")
    if not stem:
        return "未命名"
    if stem.split(".")[0].lower() in _RESERVED_NAMES:
        stem = f"_{stem}"
    return stem


def mp3_duration(path: Path) -> float | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    size = len(data)
    offset = 0
    if size >= 10 and data[:3] == b"ID3":
        tag = data[6:10]
        offset = 10 + (
            (tag[0] & 0x7F) << 21
            | (tag[1] & 0x7F) << 14
            | (tag[2] & 0x7F) << 7
            | (tag[3] & 0x7F)
        )
    samples = 0
    rate = 0
    while offset + 4 <= size:
        if data[offset] != 0xFF or (data[offset + 1] & 0xE0) != 0xE0:
            offset += 1
            continue
        version = (data[offset + 1] >> 3) & 0x03
        layer = (data[offset + 1] >> 1) & 0x03
        bitrate_index = (data[offset + 2] >> 4) & 0x0F
        rate_index = (data[offset + 2] >> 2) & 0x03
        padding = (data[offset + 2] >> 1) & 0x01
        if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
            offset += 1
            continue
        sample_rate = _MP3_RATES[version][rate_index]
        frame = (
            (144 if version == 3 else 72)
            * _MP3_BITRATES[1 if version == 3 else 2][bitrate_index]
            * 1000
            // sample_rate
            + padding
        )
        if frame <= 4:
            offset += 1
            continue
        samples += 1152 if version == 3 else 576
        rate = sample_rate
        offset += frame
    return samples / rate if samples and rate else None


def _atomic_write(path: Path, data: bytes) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, text.encode("utf-8"))


class MusicArchive:
    def __init__(self, music_dir: Path) -> None:
        self.music_dir = music_dir

    def store(self, job: GenerationJob, audio: bytes) -> dict:
        target = self.music_dir / job.song_id
        target.mkdir(parents=True, exist_ok=True)
        master_name = f"{file_stem(job.request.title)}.mp3"
        audio_path = target / master_name
        _atomic_write(audio_path, audio)
        _atomic_write(target / "lyrics.txt", job.request.lyrics.encode("utf-8"))
        request_data = json.dumps(
            {**job.request.model_dump(), "output_format": "mp3"},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8") + b"\n"
        _atomic_write(target / "request.json", request_data)
        duration = mp3_duration(audio_path)
        manifest = {
            "version": 1,
            "id": job.song_id,
            "title": job.request.title,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
            "provider": job.provider,
            "job_id": job.id,
            "status": "ready",
            "lyrics_status": "pending",
            "duration_seconds": duration,
            "audio": master_name,
            "files": [
                {"role": "master", "rel_path": master_name, "bytes": len(audio), "mime": "audio/mpeg"},
                {
                    "role": "lyrics",
                    "rel_path": "lyrics.txt",
                    "bytes": len(job.request.lyrics.encode("utf-8")),
                    "mime": "text/plain",
                },
                {
                    "role": "request",
                    "rel_path": "request.json",
                    "bytes": len(request_data),
                    "mime": "application/json",
                },
            ],
        }
        manifest_data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        _atomic_write(target / "manifest.json", manifest_data)
        return manifest

    def record_lyrics(
        self,
        song_id: str,
        status: str,
        *,
        updated_at: str,
        lines: list[dict] | None = None,
        stats: dict | None = None,
        backend: dict | None = None,
        low_confidence_line_indexes: list[int] | None = None,
        error: str | None = None,
        lrc_name: str | None = None,
    ) -> dict:
        with LYRICS_LOCK:
            target = self.song_dir(song_id)
            manifest = self.read_manifest(target)
            if manifest.get("id") != song_id:
                raise ValueError("歌曲清单 id 不匹配")
            manifest["lyrics_status"] = status
            manifest["updated_at"] = updated_at
            manifest["lyrics"] = {
                "status": status,
                "updated_at": updated_at,
                "lines": lines or [],
                "stats": stats,
                "backend": backend,
                "low_confidence_line_indexes": low_confidence_line_indexes or [],
                "error": error,
            }
            files = [
                item
                for item in manifest.get("files", [])
                if isinstance(item, dict) and item.get("role") not in {"lrc", "alignment"}
            ]
            if lrc_name is not None:
                if Path(lrc_name).name != lrc_name or Path(lrc_name).suffix.lower() != ".lrc":
                    raise ValueError("非法 LRC 文件名")
                lrc_path = target / lrc_name
                files.append(
                    {
                        "role": "lrc",
                        "rel_path": lrc_name,
                        "bytes": lrc_path.stat().st_size,
                        "mime": "text/plain; charset=utf-8",
                    }
                )
            alignment_path = target / "alignment.json"
            if alignment_path.is_file():
                files.append(
                    {
                        "role": "alignment",
                        "rel_path": "alignment.json",
                        "bytes": alignment_path.stat().st_size,
                        "mime": "application/json",
                    }
                )
            manifest["files"] = files
            data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            _atomic_write(target / "manifest.json", data)
            return manifest

    def song_dir(self, song_id: str) -> Path:
        target = (self.music_dir / song_id).resolve()
        root = self.music_dir.resolve()
        if target.parent != root:
            raise ValueError("非法歌曲 id")
        return target

    @staticmethod
    def read_manifest(target: Path) -> dict:
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("无效的歌曲清单")
        return manifest

    def remove(self, song_id: str) -> None:
        """彻底删除一首歌的所有文件。

        先落一个空文件 ``.deleting`` 作为墓碑：删除过程中歌曲目录不再被视为有效歌曲，
        即便仍有文件被占用而无法删除，列表也不会重新收录它。全部删净后墓碑随目录消失。
        删除失败只记日志，不抛异常打断上层（任务已被取消）。
        """
        try:
            target = self.song_dir(song_id)
        except ValueError:
            return
        if not target.is_dir():
            return
        tombstone = target / ".deleting"
        try:
            _atomic_write(tombstone, b"")
        except OSError as exc:
            logger.warning("无法写入删除墓碑 %s：%s", tombstone, exc)
        failed = False
        for child in sorted(target.rglob("*"), reverse=True):
            if child.name == ".deleting":
                continue
            if child.is_file() or child.is_symlink():
                try:
                    child.unlink()
                except OSError as exc:
                    failed = True
                    logger.warning("删除歌曲 %s 的文件失败 %s：%s", song_id, child, exc)
            elif child.is_dir():
                try:
                    child.rmdir()
                except OSError as exc:
                    failed = True
                    logger.warning("删除歌曲 %s 的目录失败 %s：%s", song_id, child, exc)
        if not failed:
            try:
                tombstone.unlink()
            except OSError as exc:
                failed = True
                logger.warning("删除歌曲 %s 的墓碑失败 %s：%s", song_id, tombstone, exc)
        if not failed:
            try:
                target.rmdir()
            except OSError as exc:
                failed = True
                logger.warning("删除歌曲 %s 的目录失败 %s：%s", song_id, target, exc)
        if failed:
            logger.warning("歌曲 %s 未完全删除，已保留删除墓碑等待下次清理", song_id)

    def import_audio(
        self,
        song_id: str,
        title: str,
        audio_bytes: bytes,
        *,
        lrc_bytes: bytes | None = None,
    ) -> dict:
        """从外部 MP3 + 可选 LRC 导入歌曲，写 manifest 返回。"""
        from datetime import datetime, timezone

        target = self.song_dir(song_id)
        target.mkdir(parents=True, exist_ok=True)
        master_name = f"{file_stem(title)}.mp3"
        audio_path = target / master_name
        _atomic_write(audio_path, audio_bytes)
        duration = mp3_duration(audio_path)
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        lrc_name: str | None = None
        files: list[dict] = [
            {
                "role": "master",
                "rel_path": master_name,
                "bytes": len(audio_bytes),
                "mime": "audio/mpeg",
            }
        ]
        lyrics_status = "missing"
        parsed_lines: list[dict] | None = None
        if lrc_bytes:
            raw_text = decode_lrc_bytes(lrc_bytes)
            lrc_name = f"{file_stem(title)}.lrc"
            lrc_path = target / lrc_name
            try:
                parsed_lines = parse_lrc(raw_text, repair_order=True)
            except ValueError:
                # 无法解析的 LRC 仍保留原文件，但不注册歌词，避免界面显示“就绪却空白”
                parsed_lines = None
            _atomic_write(
                lrc_path,
                (serialize_lrc(parsed_lines) if parsed_lines else raw_text).encode("utf-8"),
            )
            _atomic_write(
                target / "lyrics.txt",
                (
                    "".join(f"{line['text']}\n" for line in parsed_lines)
                    if parsed_lines
                    else raw_text
                ).encode("utf-8"),
            )
            files.append(
                {
                    "role": "lrc",
                    "rel_path": lrc_name,
                    "bytes": lrc_path.stat().st_size,
                    "mime": "text/plain; charset=utf-8",
                }
            )
            lyrics_status = "ready" if parsed_lines else "missing"
        manifest = {
            "version": 1,
            "id": song_id,
            "title": title,
            "created_at": now,
            "updated_at": now,
            "provider": "imported",
            "status": "ready",
            "lyrics_status": lyrics_status,
            "duration_seconds": duration,
            "audio": master_name,
            "files": files,
        }
        manifest_data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        _atomic_write(target / "manifest.json", manifest_data)
        if parsed_lines and lrc_name is not None:
            # 导入歌词同步写入 manifest，歌词面板与后续对齐都依赖这份数据
            return self.record_lyrics(
                song_id,
                "ready",
                updated_at=now,
                lines=parsed_lines,
                lrc_name=lrc_name,
            )
        return manifest
