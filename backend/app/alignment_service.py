"""音频落盘后的异步歌词对齐队列。"""

from __future__ import annotations

import json
import logging
import math
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.aligner_bridge import run_aligner, terminate_running_aligner
from app.archive import LYRICS_LOCK, MusicArchive, atomic_write_text
from app.lrc import (
    aggregate_words,
    detect_language,
    estimated_lines,
    has_singable_text,
    instrumental_lines,
    serialize_lrc,
)

logger = logging.getLogger(__name__)
AlignerRunner = Callable[..., dict[str, Any]]


class ModelNotReadyError(RuntimeError):
    """所选模型尚未下载完成；歌曲保持排队，等模型就绪后再用指定模型重算。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class LyricsAlignmentService:
    def __init__(
        self,
        data_dir: Path,
        *,
        runner: AlignerRunner | None = None,
        minimum_coverage: float = 0.35,
        readiness_gate: Callable[[], bool] | None = None,
        device_provider: Callable[[], str] | None = None,
        model_provider: Callable[[], str] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.archive = MusicArchive(data_dir / "music")
        self.runner = runner or run_aligner
        self.minimum_coverage = minimum_coverage
        self.readiness_gate = readiness_gate
        self.device_provider = device_provider
        self.model_provider = model_provider
        self._queue: deque[str] = deque()
        self._queued: set[str] = set()
        # 已删除歌曲：强制跳过写回，即使正在运行的子进程尚未结束
        self._abandoned: set[str] = set()
        self._condition = threading.Condition(threading.RLock())
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def enqueue(self, song_id: str) -> bool:
        """只入队并立即返回，音频播放与生成任务状态无需等待模型。"""
        self.archive.song_dir(song_id)
        with self._condition:
            if song_id in self._queued:
                return False
            self._queue.append(song_id)
            self._queued.add(song_id)
            self._condition.notify_all()
        logger.info("歌词对齐已排队：%s", song_id)
        return True

    def retry(self, song_id: str) -> bool:
        """把失败的歌词重新置为待处理并排队，不触碰音频文件。

        已在队列或正在处理时直接返回，避免把已有的对齐结果改回 pending 并清空 lines。
        """
        self.archive.song_dir(song_id)
        with self._condition:
            if song_id in self._queued:
                return False
        manifest = self.archive.read_manifest(self.archive.song_dir(song_id))
        status = manifest.get("lyrics_status")
        if status == "processing":
            return False
        if status != "pending":
            self.archive.record_lyrics(song_id, "pending", updated_at=_utc_now(), error=None)
        return self.enqueue(song_id)

    def _next(self) -> str | None:
        with self._condition:
            return self._queue.popleft() if self._queue else None

    def forget(self, song_id: str) -> bool:
        """歌曲被删除时调用：移出待处理队列并标记为放弃，之后不再写回。

        不终止正在运行的子进程，只保证它跑完后不会重新落地 LRC/manifest。
        返回是否真的移除了一个排队或正在处理的任务。
        """
        with self._condition:
            removed = song_id in self._queued
            if song_id in self._queue:
                self._queue = deque(item for item in self._queue if item != song_id)
            self._queued.discard(song_id)
            self._abandoned.add(song_id)
            self._condition.notify_all()
        if removed:
            logger.info("歌词对齐已放弃（歌曲已删除）：%s", song_id)
        return removed

    def _is_abandoned(self, song_id: str) -> bool:
        with self._condition:
            return song_id in self._abandoned

    def _finish(self, song_id: str) -> None:
        with self._condition:
            self._queued.discard(song_id)
            self._abandoned.discard(song_id)
            self._condition.notify_all()

    def run_once(self) -> bool:
        if self.readiness_gate is not None and not self.readiness_gate():
            return False
        song_id = self._next()
        if song_id is None:
            return False
        retry_when_ready = False
        try:
            self.process(song_id)
        except ModelNotReadyError as exc:
            # 不能改成 failed，否则会退回旧 LRC；保持排队等指定模型下载完成
            retry_when_ready = True
            logger.info("歌词对齐等待模型就绪：%s（%s）", song_id, exc)
        except Exception as exc:  # 单首失败不能杀死队列，原因写入对应清单
            logger.exception("歌词对齐失败：%s", song_id)
            try:
                self.archive.record_lyrics(
                    song_id,
                    "failed",
                    updated_at=_utc_now(),
                    error=str(exc) or exc.__class__.__name__,
                )
            except Exception:
                logger.exception("无法保存歌词失败状态：%s", song_id)
        finally:
            self._finish(song_id)
        if retry_when_ready:
            self.enqueue(song_id)
        return True

    def _paths(self, song_id: str) -> tuple[Path, dict, Path, str]:
        target = self.archive.song_dir(song_id)
        manifest = self.archive.read_manifest(target)
        audio_name = manifest.get("audio")
        if (
            not isinstance(audio_name, str)
            or Path(audio_name).name != audio_name
            or Path(audio_name).suffix.lower() != ".mp3"
        ):
            raise RuntimeError("歌曲清单中的音频路径无效")
        audio_path = target / audio_name
        if not audio_path.is_file():
            raise RuntimeError("待对齐音频不存在")
        return target, manifest, audio_path, audio_name

    @staticmethod
    def _stats(payload: dict[str, Any]) -> dict[str, Any]:
        raw = payload.get("stats")
        stats = dict(raw) if isinstance(raw, dict) else {}
        try:
            coverage = float(stats.get("coverage", 0.0))
        except (TypeError, ValueError):
            coverage = 0.0
        stats["coverage"] = max(0.0, min(1.0, coverage)) if math.isfinite(coverage) else 0.0
        low_confidence = stats.get("low_confidence_lines")
        stats["low_confidence_lines"] = (
            sorted({int(index) for index in low_confidence if isinstance(index, int) and not isinstance(index, bool)})
            if isinstance(low_confidence, list)
            else []
        )
        return stats

    @staticmethod
    def _instrumental_audio(stats: dict[str, Any]) -> bool:
        try:
            asr_chars = int(stats.get("asr_chars", 0))
        except (TypeError, ValueError):
            asr_chars = 0
        activity = stats.get("vocal_activity")
        no_activity = (
            isinstance(activity, list)
            and len(activity) == 2
            and all(isinstance(value, (int, float)) and float(value) <= 0 for value in activity)
        )
        return asr_chars == 0 and no_activity

    def process(self, song_id: str) -> None:
        if self._is_abandoned(song_id):
            logger.info("歌曲已删除，跳过歌词对齐：%s", song_id)
            self._finish(song_id)
            return
        target, manifest, audio_path, audio_name = self._paths(song_id)
        self.archive.record_lyrics(song_id, "processing", updated_at=_utc_now())
        lyrics_text = (target / "lyrics.txt").read_text(encoding="utf-8")
        if not has_singable_text(lyrics_text):
            self._save_success(
                song_id,
                audio_path,
                status="instrumental",
                lines=instrumental_lines(),
                payload={},
                stats={"coverage": 0.0, "low_confidence_lines": []},
                error=None,
            )
            logger.info("无可唱文本，已保存纯音乐 LRC：%s", audio_name)
            return

        model_size = self.model_provider() if self.model_provider is not None else "small"
        model_path = self.data_dir / "models" / f"faster-whisper-{model_size}"
        model = str(model_path) if (model_path / "model.bin").is_file() else None
        if model is None and self.model_provider is not None:
            # 指定模型优先：绝不回退到之前的模型，等待下载完成后用所选模型计算
            if self.readiness_gate is not None:
                raise ModelNotReadyError(
                    f"正在等待所选歌词对齐模型 faster-whisper-{model_size} 下载完成"
                )
            raise RuntimeError(
                f"所选歌词对齐模型 faster-whisper-{model_size} 尚未准备完成，请等待下载后重试"
            )
        device = self.device_provider() if self.device_provider is not None else "cpu"
        options = {
            "cache_dir": self.data_dir / "cache",
            "log_path": self.data_dir / "logs" / f"align-{song_id}.log",
            "model": model,
            "language": detect_language(lyrics_text),
        }
        try:
            payload = self.runner(
                audio_path,
                lyrics_text,
                audio_path.with_suffix(".vocals.wav"),
                device=device,
                **options,
            )
        except Exception as exc:
            if device != "cuda":
                raise
            # GPU 驱动或显存问题不应让整首歌失败，降级 CPU 重跑一次
            logger.warning("CUDA 处理失败，自动降级 CPU 重试：%s", exc)
            payload = self.runner(
                audio_path,
                lyrics_text,
                audio_path.with_suffix(".vocals.wav"),
                device="cpu",
                **options,
            )
            if isinstance(payload, dict):
                backend = payload.get("backend")
                if isinstance(backend, dict):
                    backend["degraded"] = True
        if not isinstance(payload, dict):
            raise RuntimeError("对齐器返回格式无效")
        stats = self._stats(payload)
        low_confidence = stats["low_confidence_lines"]
        if self._instrumental_audio(stats):
            self._save_success(
                song_id,
                audio_path,
                status="instrumental",
                lines=instrumental_lines(),
                payload=payload,
                stats=stats,
                error=None,
            )
            logger.info("未检测到演唱人声，已保存纯音乐 LRC：%s", audio_name)
            return

        real_lines = aggregate_words(lyrics_text, payload.get("words") or [])
        coverage = float(stats["coverage"])
        if coverage < self.minimum_coverage or not real_lines:
            reason = (
                f"真实歌词对齐覆盖率仅 {coverage:.1%}，已改用明确标记的估算时间；"
                "请结合低置信行人工复核"
            )
            duration = manifest.get("duration_seconds")
            lines = estimated_lines(
                lyrics_text,
                float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
            )
            if not lines:
                raise RuntimeError("真实对齐未产生有效歌词行，且无法生成估算歌词")
            self._save_success(
                song_id,
                audio_path,
                status="estimated",
                lines=lines,
                payload=payload,
                stats=stats,
                error=reason,
            )
            logger.warning("%s：%s", audio_name, reason)
            return

        self._save_success(
            song_id,
            audio_path,
            status="ready",
            lines=real_lines,
            payload=payload,
            stats=stats,
            error=None,
        )
        logger.info(
            "真实 LRC 已保存：%s（覆盖率 %.1f%%，低置信行 %s）",
            audio_path.with_suffix(".lrc").name,
            coverage * 100,
            low_confidence,
        )

    def _save_success(
        self,
        song_id: str,
        audio_path: Path,
        *,
        status: str,
        lines: list[dict[str, Any]],
        payload: dict[str, Any],
        stats: dict[str, Any],
        error: str | None,
    ) -> None:
        if self._is_abandoned(song_id):
            logger.warning("歌曲已删除，跳过歌词写回：%s", song_id)
            return
        target = audio_path.parent
        updated_at = _utc_now()
        lrc_path = audio_path.with_suffix(".lrc")
        backend = payload.get("backend") if isinstance(payload.get("backend"), dict) else {}
        alignment = {
            "status": status,
            "updated_at": updated_at,
            "backend": backend,
            "stats": stats,
            "low_confidence_line_indexes": stats.get("low_confidence_lines", []),
            "error": error,
            "words": payload.get("words", []),
        }
        with LYRICS_LOCK:
            # 删除过程会先落 .deleting 墓碑；命中说明歌曲已删除，不能再重建目录/manifest
            if (
                self._is_abandoned(song_id)
                or not target.is_dir()
                or (target / ".deleting").exists()
            ):
                logger.warning("歌曲已删除，跳过歌词写回：%s", song_id)
                return
            atomic_write_text(lrc_path, serialize_lrc(lines))
            atomic_write_text(
                target / "alignment.json",
                json.dumps(alignment, ensure_ascii=False, indent=2) + "\n",
            )
            self.archive.record_lyrics(
                song_id,
                status,
                updated_at=updated_at,
                lines=lines,
                stats=stats,
                backend=backend,
                low_confidence_line_indexes=stats.get("low_confidence_lines", []),
                error=error,
                lrc_name=lrc_path.name,
            )

    def start(self) -> None:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._worker, name="lyrics-alignment", daemon=True)
            self._thread.start()
        music_dir = self.data_dir / "music"
        if music_dir.is_dir():
            for entry in music_dir.iterdir():
                if not entry.is_dir() or (entry / ".deleting").exists():
                    continue
                try:
                    manifest = self.archive.read_manifest(entry)
                    if manifest.get("lyrics_status") in {"pending", "processing"}:
                        self.enqueue(entry.name)
                except (OSError, ValueError):
                    continue

    def _worker(self) -> None:
        while not self._stop.is_set():
            if self.readiness_gate is not None and not self.readiness_gate():
                with self._condition:
                    self._condition.wait(timeout=0.5)
                continue
            if not self.run_once():
                with self._condition:
                    if not self._stop.is_set() and not self._queue:
                        self._condition.wait()

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        # join 前先终止正在运行的 worker 子进程，否则线程会一直等模型跑完
        terminate_running_aligner()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def wait_until_idle(self, timeout: float = 5.0) -> bool:
        """供本机集成测试等待队列；不触发模型或下载。"""
        import time

        deadline = time.monotonic() + timeout
        with self._condition:
            while self._queued and time.monotonic() < deadline:
                self._condition.wait(max(0.0, deadline - time.monotonic()))
            return not self._queued
