"""把词级对齐结果聚合为逐行 LRC，不在这里执行音频识别。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Iterable

_SECTION_TAG = re.compile(r"^\[[^\]]+\]$")


def lyric_lines(lyrics_text: str) -> list[tuple[int, str]]:
    """返回 (与 worker 一致的逻辑行号, 原文)，跳过空行和段落标签。"""
    result: list[tuple[int, str]] = []
    for raw in (lyrics_text or "").splitlines():
        text = raw.strip()
        if not text or _SECTION_TAG.fullmatch(text):
            continue
        result.append((len(result), text))
    return result


def has_singable_text(lyrics_text: str) -> bool:
    return any(any(char.isalnum() for char in text) for _, text in lyric_lines(lyrics_text))


def format_timestamp(seconds: float) -> str:
    centiseconds = max(0, int(seconds * 100 + 0.5))
    minutes, remainder = divmod(centiseconds, 6000)
    whole_seconds, fraction = divmod(remainder, 100)
    return f"{minutes:02d}:{whole_seconds:02d}.{fraction:02d}"


def serialize_lrc(lines: Iterable[dict[str, Any]]) -> str:
    return "".join(
        f"[{format_timestamp(float(line['start_seconds']))}]{line['text']}\n" for line in lines
    )


def aggregate_words(lyrics_text: str, words: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """每行采用首个有效词的真实起点；没有有效词的演唱行不虚构时间。"""
    by_line: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for word in words:
        try:
            raw_line_index = word["line"]
            if isinstance(raw_line_index, bool):
                continue
            line_index = int(raw_line_index)
            start = float(word["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(start) or start < 0:
            continue
        by_line[line_index].append(word)

    result: list[dict[str, Any]] = []
    for line_index, text in lyric_lines(lyrics_text):
        candidates: list[tuple[float, int, dict[str, Any]]] = []
        for order, word in enumerate(by_line.get(line_index, [])):
            try:
                start = float(word["start"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(start) and start >= 0:
                candidates.append((start, order, word))
        if not candidates:
            continue
        start = min(candidates, key=lambda item: (item[0], item[1]))[0]
        confidences: list[float] = []
        for word in by_line[line_index]:
            try:
                confidence = float(word.get("confidence"))
            except (TypeError, ValueError):
                continue
            if math.isfinite(confidence):
                confidences.append(max(0.0, min(1.0, confidence)))
        result.append(
            {
                "line_index": line_index,
                "start_seconds": round(start, 3),
                "text": text,
                "estimated": False,
                "confidence": round(sum(confidences) / len(confidences), 4)
                if confidences
                else None,
            }
        )
    return result


def estimated_lines(lyrics_text: str, duration_seconds: float | None) -> list[dict[str, Any]]:
    """明确标记的均分降级，仅在真实对齐覆盖率不足时使用。"""
    source = lyric_lines(lyrics_text)
    if not source:
        return []
    duration = (
        float(duration_seconds)
        if duration_seconds is not None and math.isfinite(duration_seconds) and duration_seconds > 0
        else float(len(source) * 3)
    )
    step = duration / len(source)
    return [
        {
            "line_index": line_index,
            "start_seconds": round(position * step, 3),
            "text": f"【估算】{text}",
            "estimated": True,
            "confidence": 0.0,
        }
        for position, (line_index, text) in enumerate(source)
    ]


def instrumental_lines() -> list[dict[str, Any]]:
    return [
        {
            "line_index": 0,
            "start_seconds": 0.0,
            "text": "纯音乐，请欣赏",
            "estimated": False,
            "confidence": None,
        }
    ]
