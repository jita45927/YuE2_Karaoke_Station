"""API 用量流水：记录云端生成任务与 LLM 调用的本地统计。

流水追加写入 data/usage/events.jsonl，读取或写入失败都不影响生成与对话主流程。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.models import GenerationJob

logger = logging.getLogger(__name__)

# 中国无夏令时，固定 UTC+8 可避免 Windows 打包环境缺少 tzdata
CN_TZ = timezone(timedelta(hours=8))
PERIODS = ("3d", "week", "month", "3month", "all")
TIMEZONE_NAME = "Asia/Shanghai"


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _parse_time(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _decimal(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return parsed if parsed.is_finite() else Decimal(0)


def _integer(value: Any) -> int:
    number = _decimal(value)
    try:
        return int(number)
    except (OverflowError, ValueError):
        return 0


def _first(mapping: dict, *keys: str) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _format_decimal(value: Decimal) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def usage_note(usage: dict | None) -> str:
    """把 RunningHub 计费字段格式化为任务完成提示里的一句消耗说明。"""
    if not isinstance(usage, dict) or not usage:
        return ""
    coins = _decimal(_first(usage, "consumeCoins", "consume_coins"))
    money = _decimal(_first(usage, "consumeMoney", "consume_money"))
    third = _decimal(
        _first(usage, "thirdPartyConsumeMoney", "third_party_consume_money", "third_party_money")
    )
    parts: list[str] = []
    if coins > 0:
        parts.append(f"RH币 {_format_decimal(coins)}")
    if money > 0:
        parts.append(f"金额 ¥{_format_decimal(money)}")
    if third > 0:
        parts.append(f"第三方 ¥{_format_decimal(third)}")
    if not parts:
        return ""
    return "本次消耗 " + " / ".join(parts)


class UsageStore:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.path = self.directory / "events.jsonl"
        self._lock = threading.RLock()
        self._seen: set[str] = set()
        self._load_seen()

    def _read_events(self) -> list[dict]:
        events: list[dict] = []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return events
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        return events

    def _load_seen(self) -> None:
        for event in self._read_events():
            identifier = event.get("id")
            if isinstance(identifier, str) and identifier:
                self._seen.add(identifier)

    def _append(self, event: dict) -> bool:
        identifier = str(event.get("id") or "")
        if not identifier:
            return False
        with self._lock:
            if identifier in self._seen:
                return False
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                logger.warning("API 用量流水写入失败", exc_info=True)
                return False
            self._seen.add(identifier)
            return True

    def record_cloud_job(
        self, job: GenerationJob, usage: dict | None, *, provider_status: str = ""
    ) -> bool:
        """记录一次云端任务终态；无 usage 时仍记录任务数与 0 费用。"""
        payload = usage if isinstance(usage, dict) else {}
        event = {
            "version": 1,
            "id": f"cloud:{job.id}",
            "kind": "cloud_music",
            "at": _utc_now(),
            "job_id": job.id,
            "song_id": job.song_id,
            "provider_task_id": job.provider_task_id,
            "provider_status": str(provider_status or ""),
            "consume_coins": float(
                _decimal(_first(payload, "consumeCoins", "consume_coins"))
            ),
            "consume_money": float(
                _decimal(_first(payload, "consumeMoney", "consume_money"))
            ),
            "third_party_money": float(
                _decimal(
                    _first(
                        payload,
                        "thirdPartyConsumeMoney",
                        "third_party_consume_money",
                        "third_party_money",
                    )
                )
            ),
            "task_cost_seconds": float(
                _decimal(_first(payload, "taskCostTime", "task_cost_time", "task_cost_seconds"))
            ),
            "has_usage": bool(payload),
        }
        return self._append(event)

    def record_llm_call(
        self,
        *,
        request_id: str,
        round_index: int,
        model: str,
        usage: dict | None,
        context: dict | None = None,
    ) -> bool:
        """记录一轮 LLM 调用；接口未返回 usage 时 token 记 0。"""
        payload = usage if isinstance(usage, dict) else {}
        prompt = _integer(_first(payload, "prompt_tokens", "input_tokens"))
        completion = _integer(_first(payload, "completion_tokens", "output_tokens"))
        total = _integer(payload.get("total_tokens")) if payload else 0
        if total <= 0:
            total = prompt + completion
        event = {
            "version": 1,
            "id": f"llm:{request_id}:{round_index}",
            "kind": "llm",
            "at": _utc_now(),
            "request_id": str(request_id or ""),
            "round": int(round_index),
            "model": str(model or ""),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": total,
            "has_usage": bool(payload),
        }
        if isinstance(context, dict):
            event["context"] = context
        return self._append(event)

    @staticmethod
    def period_start(period: str, now: datetime) -> datetime | None:
        if period == "3d":
            return now - timedelta(days=3)
        if period == "week":
            local = now.astimezone(CN_TZ)
            monday = (local - timedelta(days=local.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            return monday.astimezone(timezone.utc)
        if period == "month":
            return now - timedelta(days=30)
        if period == "3month":
            return now - timedelta(days=90)
        if period == "all":
            return None
        raise ValueError(f"未知统计时段：{period}")

    def stats(self, period: str, *, now: datetime | None = None) -> dict[str, Any]:
        """按本地时区聚合指定时段内的云端与 LLM 用量。"""
        if period not in PERIODS:
            raise ValueError(f"未知统计时段：{period}")
        end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        start = self.period_start(period, end)
        cloud = {
            "tasks": 0,
            "tasks_with_usage": 0,
            "consume_coins": Decimal(0),
            "consume_money": Decimal(0),
            "third_party_money": Decimal(0),
            "task_cost_seconds": Decimal(0),
        }
        llm = {
            "calls": 0,
            "calls_with_usage": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        seen: set[str] = set()
        for event in self._read_events():
            identifier = event.get("id")
            if isinstance(identifier, str):
                if identifier in seen:
                    continue
                seen.add(identifier)
            moment = _parse_time(event.get("at"))
            if moment is None or moment > end:
                continue
            if start is not None and moment < start:
                continue
            kind = event.get("kind")
            if kind == "cloud_music":
                cloud["tasks"] += 1
                if event.get("has_usage"):
                    cloud["tasks_with_usage"] += 1
                cloud["consume_coins"] += _decimal(event.get("consume_coins"))
                cloud["consume_money"] += _decimal(event.get("consume_money"))
                cloud["third_party_money"] += _decimal(event.get("third_party_money"))
                cloud["task_cost_seconds"] += _decimal(event.get("task_cost_seconds"))
            elif kind == "llm":
                llm["calls"] += 1
                if event.get("has_usage"):
                    llm["calls_with_usage"] += 1
                llm["prompt_tokens"] += _integer(event.get("prompt_tokens"))
                llm["completion_tokens"] += _integer(event.get("completion_tokens"))
                llm["total_tokens"] += _integer(event.get("total_tokens"))
        return {
            "period": period,
            "start": _iso(start) if start is not None else None,
            "end": _iso(end),
            "timezone": TIMEZONE_NAME,
            "cloud": {
                "tasks": cloud["tasks"],
                "tasks_with_usage": cloud["tasks_with_usage"],
                "consume_coins": float(cloud["consume_coins"]),
                "consume_money": float(cloud["consume_money"]),
                "third_party_money": float(cloud["third_party_money"]),
                "task_cost_seconds": float(cloud["task_cost_seconds"]),
            },
            "llm": llm,
        }


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
