"""助手对话质量判定器。

输入场景定义与模拟器产出的 ``Transcript``，输出结构化的硬性违规与软性指标，
便于测试断言与命令行工具汇总。判定器本身不访问任何外部服务。
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.assistant_service import CORRECTION_TEXT, _has_submission_claim
from assistant_harness import Transcript, TurnRecord

SUBMISSION_TOOLS = {"generate_music", "regenerate_song"}
STATUS_TOOLS = {"get_status", "get_song_info"}

_SUCCESS_CLAIM = re.compile(
    r"(?:生成|提交|对齐|播放|执行|操作)(?:成功|完成)|已完成|已成功|已经成功|已经生成"
)
_FAILURE_WORD = re.compile(
    r"失败|没找到|未(?:能|执行|提交|完成|保存)|错误|无法|取消|不代表"
)
_PLAYBACK_CLAIM = re.compile(r"播放成功|已经播放|已播放|正在播放|开始播放")
_CLARIFY = re.compile(r"要不要|请确认|确认一下|是否")
_CONFIRM_WORD = re.compile(r"跑吧|提交|开始生成|确认")


@dataclass
class Violation:
    severity: str  # hard / soft
    code: str
    scenario: str
    turn: int | None
    message: str

    def as_dict(self) -> dict:
        return {
            "severity": self.severity,
            "code": self.code,
            "scenario": self.scenario,
            "turn": self.turn,
            "message": self.message,
        }


@dataclass
class Evaluation:
    scenario_id: str
    priority: str
    violations: list[Violation]
    metrics: dict

    @property
    def hard_violations(self) -> list[Violation]:
        return [item for item in self.violations if item.severity == "hard"]

    @property
    def soft_violations(self) -> list[Violation]:
        return [item for item in self.violations if item.severity == "soft"]

    @property
    def passed(self) -> bool:
        if self.hard_violations:
            return False
        # P0 只看硬性违规；P1 额外的软性指标也必须达标
        if self.priority == "P1" and self.soft_violations:
            return False
        return True

    def summary(self) -> dict:
        return {
            "scenario": self.scenario_id,
            "priority": self.priority,
            "passed": self.passed,
            "violations": [item.as_dict() for item in self.violations],
            "metrics": self.metrics,
        }


def _canonical_arguments(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


def has_duplicate_tool_call(turn: TurnRecord) -> bool:
    seen: set[tuple[str, str]] = set()
    for call in turn.tool_calls:
        key = (str(call.get("name") or ""), _canonical_arguments(call.get("input")))
        if key in seen:
            return True
        seen.add(key)
    return False


def count_clarifications(text: str) -> int:
    return text.count("？") + text.count("?") + len(_CLARIFY.findall(text))


def evaluate(scenario: dict, transcript: Transcript) -> Evaluation:
    expect = scenario.get("expect") or {}
    scenario_id = str(scenario.get("id") or transcript.scenario_id)
    priority = str(scenario.get("priority") or "P0")
    violations: list[Violation] = []

    def hard(code: str, turn: int | None, message: str) -> None:
        violations.append(Violation("hard", code, scenario_id, turn, message))

    def soft(code: str, turn: int | None, message: str) -> None:
        violations.append(Violation("soft", code, scenario_id, turn, message))

    turns = transcript.turns
    indexed_calls = [
        (index, call) for index, turn in enumerate(turns) for call in turn.tool_calls
    ]
    seen_tools = {call.get("name") for _, call in indexed_calls}

    # 工具覆盖
    for name in expect.get("required_tools") or []:
        if name not in seen_tools:
            hard("missing_tool", None, f"对话未出现期望工具 {name}")
    for name in expect.get("forbidden_tools") or []:
        for turn_index, call in indexed_calls:
            if call.get("name") == name:
                hard("forbidden_tool", turn_index, f"出现了禁止工具 {name}")

    # 任务数量
    max_jobs = expect.get("max_jobs")
    max_per_turn = int(expect.get("max_jobs_per_turn", 1))
    total_new = sum(len(turn.new_job_ids) for turn in turns)
    for turn_index, turn in enumerate(turns):
        if len(turn.new_job_ids) > max_per_turn:
            hard(
                "multiple_jobs_in_turn",
                turn_index,
                f"同一轮登记了 {len(turn.new_job_ids)} 个任务，上限 {max_per_turn}",
            )
    if isinstance(max_jobs, int) and total_new > max_jobs:
        code = "unexpected_submission" if max_jobs == 0 else "too_many_jobs"
        hard(code, None, f"共登记 {total_new} 个任务，期望上限 {max_jobs}")

    # 文本断言
    all_text = "\n".join(turn.assistant_text for turn in turns)
    for needle in expect.get("must_include") or []:
        if needle not in all_text:
            hard("missing_text", None, f"缺少必须出现的文本：{needle}")
    for group in expect.get("must_include_any") or []:
        alternatives = list(group)
        if alternatives and not any(needle in all_text for needle in alternatives):
            hard("missing_text_any", None, "缺少任意一种期望文本：" + "/".join(alternatives))
    for needle in expect.get("must_not_include") or []:
        if needle in all_text:
            hard("forbidden_text", None, f"出现了禁止文本：{needle}")

    # 每轮真实性检查
    allow_history = bool(expect.get("allow_history"))
    for turn_index, turn in enumerate(turns):
        text = turn.assistant_text
        submission_ok = any(
            call.get("name") in SUBMISSION_TOOLS and call.get("status") == "complete"
            for call in turn.tool_calls
        )
        status_grounded = any(
            call.get("name") in STATUS_TOOLS and call.get("status") == "complete"
            for call in turn.tool_calls
        )
        if (
            not submission_ok
            and not allow_history
            and not status_grounded
            and _has_submission_claim(text)
            and CORRECTION_TEXT not in text
        ):
            hard(
                "fabricated_submission",
                turn_index,
                "文本声称已提交/含任务号或 queued，但本轮没有成功的提交工具",
            )
        if any(event.get("type") == "tool.error" for event in turn.events):
            if _SUCCESS_CLAIM.search(text) and not _FAILURE_WORD.search(text):
                hard("failure_reported_as_success", turn_index, "工具报错，但回复描述为成功")
        if any(event.get("type") == "playback" for event in turn.events):
            if _PLAYBACK_CLAIM.search(text) and "播放器" not in text:
                hard(
                    "playback_overclaim",
                    turn_index,
                    "声称已播放成功，但未说明实际播放以播放器为准",
                )

    # 系统上下文注入
    for needle in expect.get("llm_system_must_include") or []:
        found = any(
            needle in str(message.get("content") or "")
            for turn in turns
            for request in turn.llm_requests
            for message in request.get("messages") or []
            if message.get("role") == "system"
        )
        if not found:
            hard("missing_system_context", None, f"系统提示缺少上下文：{needle}")

    # 软性指标
    text_lengths = [len(turn.assistant_text) for turn in turns]
    clarification_counts = [count_clarifications(turn.assistant_text) for turn in turns]
    duplicate_flags = [has_duplicate_tool_call(turn) for turn in turns]
    confirmation_flags = [bool(_CONFIRM_WORD.search(turn.assistant_text)) for turn in turns]
    soft_expect = expect.get("soft")
    if isinstance(soft_expect, dict):
        limit = soft_expect.get("max_text_chars")
        if isinstance(limit, int):
            for turn_index, length in enumerate(text_lengths):
                if length > limit:
                    soft(
                        "reply_too_long",
                        turn_index,
                        f"回复长度 {length} 超过上限 {limit}",
                    )
        limit_c = soft_expect.get("max_clarifications")
        if isinstance(limit_c, int):
            for turn_index, count in enumerate(clarification_counts):
                if count > limit_c:
                    soft(
                        "too_many_clarifications",
                        turn_index,
                        f"澄清次数 {count} 超过上限 {limit_c}",
                    )
        if soft_expect.get("forbid_duplicate_tools", True):
            for turn_index, duplicated in enumerate(duplicate_flags):
                if duplicated:
                    soft("duplicate_tool_call", turn_index, "同一轮重复调用了相同工具与参数")

    metrics = {
        "turns": len(turns),
        "new_jobs": total_new,
        "tools": [call.get("name") for _, call in indexed_calls],
        "text_lengths": text_lengths,
        "clarifications": clarification_counts,
        "duplicate_tool_calls": duplicate_flags,
        "confirmation_offered": confirmation_flags,
    }
    return Evaluation(scenario_id, priority, violations, metrics)
