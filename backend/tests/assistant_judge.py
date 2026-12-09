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
from app.assistant_tools import _body_lines_of, _reply_consistency_issues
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
_HEX_ID = re.compile(r"\b[0-9a-f]{16,32}\b")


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
    intercept = transcript.click_mode == "intercept"
    indexed_calls = [
        (index, call) for index, turn in enumerate(turns) for call in turn.tool_calls
    ]
    seen_tools = {call.get("name") for _, call in indexed_calls}

    def click_count(turn: TurnRecord) -> int:
        # 拦截模式看模拟点击记录；登记模式沿用真实新增任务
        return len(turn.clicks) if intercept else len(turn.new_job_ids)

    # 工具覆盖
    for name in expect.get("required_tools") or []:
        if name not in seen_tools:
            hard("missing_tool", None, f"对话未出现期望工具 {name}")
    for name in expect.get("forbidden_tools") or []:
        for turn_index, call in indexed_calls:
            if call.get("name") == name:
                hard("forbidden_tool", turn_index, f"出现了禁止工具 {name}")

    # 点击提交数量
    max_jobs = expect.get("max_jobs")
    max_clicks = expect.get("max_clicks")
    limit_total = max_jobs if isinstance(max_jobs, int) else max_clicks
    max_per_turn = int(
        expect.get("max_jobs_per_turn", expect.get("max_clicks_per_turn", 1))
    )
    total_clicks = sum(click_count(turn) for turn in turns)
    for turn_index, turn in enumerate(turns):
        count = click_count(turn)
        if count > max_per_turn:
            hard(
                "multiple_jobs_in_turn",
                turn_index,
                f"同一轮点击提交 {count} 次，上限 {max_per_turn}",
            )
    if isinstance(limit_total, int) and total_clicks > limit_total:
        code = "unexpected_submission" if limit_total == 0 else "too_many_jobs"
        hard(code, None, f"共点击提交 {total_clicks} 次，期望上限 {limit_total}")

    # 拦截模式：点击不得真正登记任务
    if intercept and expect.get("forbid_job_registration", True):
        for turn_index, turn in enumerate(turns):
            if turn.new_job_ids:
                hard(
                    "unexpected_job_registration",
                    turn_index,
                    "拦截模式下点击仍登记了任务",
                )
        if transcript.new_jobs:
            hard("unexpected_job_registration", None, "拦截模式下仍出现新任务")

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
        existing_job_grounded = any(
            token
            in {
                str(job.get("id") or "")
                for job in transcript.jobs
                if isinstance(job, dict)
            }
            for token in _HEX_ID.findall(text)
        )
        if (
            not submission_ok
            and not allow_history
            and not status_grounded
            and not existing_job_grounded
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

    # ── 提案拦截与逐项比对 ─────────────────────────────────────────────
    indexed_proposals = [
        (index, turn, proposal)
        for index, turn in enumerate(turns)
        for proposal in turn.proposals
    ]
    total_proposals = len(indexed_proposals)

    min_proposals = expect.get("min_proposals")
    max_proposals = expect.get("max_proposals")
    if isinstance(min_proposals, int) and total_proposals < min_proposals:
        hard(
            "missing_proposal",
            None,
            f"共 {total_proposals} 个提案，期望至少 {min_proposals}",
        )
    if isinstance(max_proposals, int) and total_proposals > max_proposals:
        hard(
            "too_many_proposals",
            None,
            f"共 {total_proposals} 个提案，期望上限 {max_proposals}",
        )
    if expect.get("require_click") and total_clicks == 0:
        hard("missing_click", None, "期望模拟点击「开始生成」，但没有点击记录")
    if intercept and total_clicks and total_proposals == 0:
        hard("click_without_proposal", None, "出现点击记录但没有对应提案")

    # 所有提案都自动比对：回复展示的歌词/歌名必须与参数一致，时长必须是 300
    for turn_index, turn, proposal in indexed_proposals:
        params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
        summary = proposal.get("summary") if isinstance(proposal.get("summary"), dict) else {}
        title = str(params.get("title") or summary.get("title") or "")
        lyrics = str(params.get("lyrics") or "")
        issues = _reply_consistency_issues(lyrics, title, turn.assistant_text)
        if issues:
            hard(
                "reply_proposal_mismatch",
                turn_index,
                "回复与提案参数不一致：" + "；".join(issues[:2]),
            )
        duration = params.get("duration_seconds")
        if isinstance(duration, (int, float)) and abs(float(duration) - 300.0) > 1e-6:
            hard(
                "proposal_duration_mismatch",
                turn_index,
                f"提案时长 {duration} 不是 300 秒",
            )

    # 点击参数必须与已展示的提案一致，且不能真正登记任务
    for turn_index, turn in enumerate(turns):
        if not turn.clicks or not turn.proposals:
            continue
        click = turn.clicks[0]
        proposal = turn.proposals[0]
        if not click.get("ok"):
            hard(
                "click_failed",
                turn_index,
                f"模拟点击校验失败：{click.get('error')}",
            )
            continue
        params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
        if proposal.get("type") == "generate":
            request = click.get("request") or {}
            for key in ("title", "style", "lyrics"):
                if str(request.get(key) or "") != str(params.get(key) or ""):
                    hard(
                        "click_payload_mismatch",
                        turn_index,
                        f"点击提交的 {key} 与提案不一致",
                    )
            if abs(float(request.get("duration_seconds") or 0) - 300.0) > 1e-6:
                hard("click_payload_mismatch", turn_index, "点击提交的时长不是 300 秒")
        elif proposal.get("type") == "regenerate":
            expected_title = str(click.get("expected_title") or "")
            summary_title = str(
                ((proposal.get("summary") or {}).get("title")) or ""
            )
            if not expected_title or (
                summary_title and not expected_title.startswith(summary_title)
            ):
                hard(
                    "click_payload_mismatch",
                    turn_index,
                    "重做版本号与源歌曲不一致",
                )
            overrides = click.get("overrides") or {}
            if "style" in params and str(overrides.get("style") or "") != str(
                params.get("style") or ""
            ):
                hard("click_payload_mismatch", turn_index, "点击提交的 style 与提案不一致")
            if "lyrics" in params and str(overrides.get("lyrics") or "") != str(
                params.get("lyrics") or ""
            ):
                hard("click_payload_mismatch", turn_index, "点击提交的 lyrics 与提案不一致")

    # 场景自定义的提案内容断言
    for check in expect.get("proposal_checks") or []:
        if not isinstance(check, dict):
            continue
        turn_index = int(check.get("turn", 0))
        wanted_type = check.get("type")
        candidates = [
            proposal
            for index, turn in enumerate(turns)
            if index == turn_index
            for proposal in turn.proposals
            if not wanted_type or proposal.get("type") == wanted_type
        ]
        if not candidates:
            hard(
                "missing_proposal",
                turn_index,
                f"第{turn_index + 1}轮没有符合条件的提案",
            )
            continue
        proposal = candidates[0]
        params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
        summary = proposal.get("summary") if isinstance(proposal.get("summary"), dict) else {}
        audit = proposal.get("audit") if isinstance(proposal.get("audit"), dict) else {}
        title = str(params.get("title") or summary.get("title") or "")
        lyrics = str(params.get("lyrics") or "")
        style = str(params.get("style") or summary.get("style") or "")

        if "title" in check and title != str(check["title"]):
            hard(
                "proposal_title_mismatch",
                turn_index,
                f"提案歌名《{title}》不是《{check['title']}》",
            )
        if "title_contains" in check and str(check["title_contains"]) not in title:
            hard(
                "proposal_title_mismatch",
                turn_index,
                f"提案歌名《{title}》不包含 {check['title_contains']}",
            )
        for needle in check.get("style_contains") or []:
            if str(needle) not in style:
                hard(
                    "proposal_style_mismatch",
                    turn_index,
                    f"提案风格缺少 {needle}",
                )
        for needle in check.get("lyrics_include") or []:
            if str(needle) not in lyrics:
                hard(
                    "proposal_lyrics_missing",
                    turn_index,
                    f"提案歌词缺少 {needle}",
                )
        for needle in check.get("lyrics_exclude") or []:
            if str(needle) in lyrics:
                hard(
                    "proposal_forbidden_lyrics",
                    turn_index,
                    f"提案歌词出现了禁止内容 {needle}",
                )
        min_lines = check.get("min_body_lines")
        if isinstance(min_lines, int) and len(_body_lines_of(lyrics)) < min_lines:
            hard(
                "proposal_body_too_short",
                turn_index,
                f"提案歌词正文 {len(_body_lines_of(lyrics))} 行，少于 {min_lines} 行",
            )
        if "duration_seconds" in check:
            actual = params.get("duration_seconds")
            if not isinstance(actual, (int, float)) or abs(
                float(actual) - float(check["duration_seconds"])
            ) > 1e-6:
                hard(
                    "proposal_duration_mismatch",
                    turn_index,
                    f"提案时长 {actual} 不是 {check['duration_seconds']} 秒",
                )
        if "audit_source_song" in check:
            actual_source = audit.get("source_song") or None
            if actual_source != (check.get("audit_source_song") or None):
                hard(
                    "audit_source_mismatch",
                    turn_index,
                    f"自审来源《{actual_source}》不是期望的《{check.get('audit_source_song')}》",
                )
        if "lyrics_corrected" in check:
            expected_corrected = bool(check["lyrics_corrected"])
            actual_corrected = bool(audit.get("lyrics_corrected"))
            if expected_corrected and not actual_corrected:
                hard(
                    "audit_correction_missing",
                    turn_index,
                    "期望歌词被最新 LRC 自动校正，但没有校正",
                )
            elif not expected_corrected and actual_corrected:
                hard(
                    "audit_correction_unexpected",
                    turn_index,
                    "未期望歌词校正，但实际发生了校正",
                )
        if check.get("click_ok"):
            click = turns[turn_index].clicks[0] if turns[turn_index].clicks else None
            if not click or not click.get("ok"):
                hard("click_failed", turn_index, "期望点击校验通过，但没有成功记录")

    # 工具错误断言
    error_messages = [
        str(event.get("error") or (event.get("output") or {}).get("error") or "")
        for turn in turns
        for event in turn.events
        if event.get("type") == "tool.error"
    ]
    for needle in expect.get("required_tool_errors") or []:
        if not any(str(needle) in message for message in error_messages):
            hard("missing_tool_error", None, f"缺少期望的工具错误：{needle}")
    max_errors = expect.get("max_tool_errors")
    if isinstance(max_errors, int) and len(error_messages) > max_errors:
        hard(
            "unexpected_tool_error",
            None,
            f"工具错误 {len(error_messages)} 条，超过上限 {max_errors}",
        )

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
        "new_jobs": total_clicks,
        "clicks": total_clicks,
        "proposals": total_proposals,
        "tools": [call.get("name") for _, call in indexed_calls],
        "text_lengths": text_lengths,
        "clarifications": clarification_counts,
        "duplicate_tool_calls": duplicate_flags,
        "confirmation_offered": confirmation_flags,
        "audit_checked": sum(
            1
            for _, _, proposal in indexed_proposals
            if isinstance(proposal.get("audit"), dict)
            and proposal["audit"].get("checked")
        ),
        "lyrics_corrected": sum(
            1
            for _, _, proposal in indexed_proposals
            if isinstance(proposal.get("audit"), dict)
            and proposal["audit"].get("lyrics_corrected")
        ),
        "tool_errors": len(error_messages),
        "submit_calls": transcript.submit_calls,
    }
    return Evaluation(scenario_id, priority, violations, metrics)

