"""按任务保存生成过程日志，供界面实时查看。"""

from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MAX_LINE_LENGTH = 400
MAX_FILE_BYTES = 512 * 1024
MAX_FILE_LINES = 2000


class JobLogStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._lock = threading.RLock()
        self._last_line: dict[str, str] = {}

    def _path(self, job_id: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_-]", "", job_id)[:80] or "unknown"
        return self.directory / f"{safe}.log"

    @staticmethod
    def _clean(line: str) -> str:
        text = _ANSI.sub("", str(line)).replace("\x00", "").strip()
        return text[:MAX_LINE_LENGTH]

    def append(self, job_id: str, message: object) -> None:
        lines = [self._clean(item) for item in str(message).splitlines()]
        self.extend(job_id, [line for line in lines if line])

    def extend(self, job_id: str, lines: list[str], *, timestamp: bool = True) -> None:
        if not job_id or not lines:
            return
        stamp = datetime.now().strftime("%H:%M:%S")
        prepared: list[str] = []
        with self._lock:
            last = self._last_line.get(job_id, "")
            for line in lines:
                clean = self._clean(line)
                if not clean or clean == last:
                    continue
                prepared.append(f"[{stamp}] {clean}" if timestamp else clean)
                last = clean
            if not prepared:
                return
            self._last_line[job_id] = last
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                path = self._path(job_id)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write("\n".join(prepared))
                    handle.write("\n")
                self._trim_locked(path)
            except OSError:
                # 日志只是辅助信息，写失败不能影响生成任务本身
                pass

    def _trim_locked(self, path: Path) -> None:
        try:
            if path.stat().st_size <= MAX_FILE_BYTES:
                return
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        if len(lines) <= MAX_FILE_LINES:
            return
        path.write_text("\n".join(lines[-MAX_FILE_LINES:]) + "\n", encoding="utf-8")

    def tail(self, job_id: str, after: int = 0, limit: int = 300) -> dict:
        path = self._path(job_id)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        total = len(lines)
        start = 0 if after <= 0 or after > total else after
        limit = max(1, min(int(limit), 1000))
        if total - start > limit:
            start = total - limit
        return {
            "lines": lines[start:total],
            "total": total,
            "next": total,
        }

    def remove(self, job_id: str) -> None:
        with self._lock:
            self._last_line.pop(job_id, None)
            try:
                self._path(job_id).unlink(missing_ok=True)
            except OSError:
                pass
