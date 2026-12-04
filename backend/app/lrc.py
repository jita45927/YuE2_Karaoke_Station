"""把词级对齐结果聚合为逐行 LRC，不在这里执行音频识别。"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Iterable

_SECTION_TAG = re.compile(r"^\[[^\]]+\]$")
MIN_TIMING_GAP = 0.5
MIN_LINE_MATCH_RATIO = 0.35


def repair_timing_order(lines: list[dict[str, Any]]) -> bool:
    """把倒序的开始时间向后推，修复历史对齐或人工编辑留下的异常。"""
    repaired = False
    for index in range(1, len(lines)):
        previous = float(lines[index - 1]["start_seconds"])
        if float(lines[index]["start_seconds"]) < previous:
            lines[index]["start_seconds"] = round(previous + MIN_TIMING_GAP, 3)
            repaired = True
    return repaired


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


_LRC_LINE = re.compile(r"^\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\](.*)$")
_KANA = re.compile(r"[\u3040-\u30ff]")
_HANGUL = re.compile(r"[\uac00-\ud7af]")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]")


def detect_language(lyrics_text: str) -> str:
    """按歌词字符判断识别语言，避免日语/韩语歌被强制按中文识别。"""
    text = lyrics_text or ""
    if _KANA.search(text):
        return "ja"
    if _HANGUL.search(text):
        return "ko"
    if _CJK.search(text):
        return "zh"
    if _LATIN.search(text):
        return "en"
    return "zh"


def parse_lrc(text: str, *, repair_order: bool = False) -> list[dict[str, Any]]:
    """解析手工编辑的 LRC；repair_order=True 时把倒序时间向后修正而不是报错。"""
    lines: list[dict[str, Any]] = []
    previous = -1.0
    for number, raw in enumerate((text or "").splitlines(), start=1):
        value = raw.strip()
        if not value:
            continue
        match = _LRC_LINE.match(value)
        if match is None:
            raise ValueError(f"第 {number} 行不是合法的 LRC（需要 [mm:ss.xx] 开头）")
        start = int(match.group(1)) * 60 + float(match.group(2))
        if not math.isfinite(start):
            raise ValueError(f"第 {number} 行时间格式无效")
        if start < previous:
            if not repair_order:
                raise ValueError(f"第 {number} 行时间戳必须不早于上一行")
            start = round(previous + MIN_TIMING_GAP, 3)
        previous = start
        content = match.group(3).strip()
        lines.append(
            {
                "start_seconds": round(start, 3),
                "text": content,
                "estimated": content.startswith("【估算】"),
                "confidence": None,
            }
        )
    if not lines:
        raise ValueError("LRC 不能为空")
    return lines


def serialize_lrc(lines: Iterable[dict[str, Any]]) -> str:
    return "".join(
        f"[{format_timestamp(float(line['start_seconds']))}]{line['text']}\n" for line in lines
    )


def _word_confidence(word: dict[str, Any]) -> float | None:
    try:
        value = float(word.get("confidence"))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def aggregate_words(lyrics_text: str, words: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """每行只取真实命中词的开始位置；尾部整行没有可靠命中就停止，不虚构结束时间。"""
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

    source = list(lyric_lines(lyrics_text))
    if not source:
        return []

    # 最后一行必须有足够比例的真实命中；它之后的行都是未唱出的尾部
    last_supported = -1
    for position, (line_index, _) in enumerate(source):
        grouped = by_line.get(line_index, [])
        if not grouped:
            continue
        hits = sum(1 for word in grouped if (_word_confidence(word) or 0.0) >= 0.85)
        if hits / len(grouped) >= MIN_LINE_MATCH_RATIO:
            last_supported = position
    if last_supported < 0:
        return []

    result: list[dict[str, Any]] = []
    last_start = -1.0
    for line_index, text in source[: last_supported + 1]:
        grouped = by_line.get(line_index, [])
        if not grouped:
            continue
        real_words = [word for word in grouped if (_word_confidence(word) or 0.0) >= 0.85]
        candidates = real_words or grouped
        start = min(float(word["start"]) for word in candidates)
        # 词级识别偶尔会把后一句标到前一句之前，这里只向后修正
        if start < last_start:
            start = round(last_start + MIN_TIMING_GAP, 3)
        last_start = start
        confidences: list[float] = []
        for word in grouped:
            confidence = _word_confidence(word)
            if confidence is not None:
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
