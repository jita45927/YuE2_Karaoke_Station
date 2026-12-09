"""创作助手实时回归的附加断言。

只被 ``backend/tools/assistant_regression.py`` 使用，不影响现有脚本化测试。
判定口径与 2026-12-09 的 glm-4-flash 评测一致，并做了 JSON 化（轮次索引可能是字符串）。
"""
from __future__ import annotations

import json
import re

from app.assistant_tools import _body_lines_of, _parse_lyric_sections

DURATION_CAP = 300.0
HEX_ID_RE = re.compile(r"\b[0-9a-f]{16,32}\b")


def _turn_map(value, index):
    """兼容 JSON 把 int 键转成 str 的情况。"""
    if not isinstance(value, dict):
        return None
    if index in value:
        return value[index]
    return value.get(str(index))


def messages_text(messages: list[dict]) -> str:
    return "\n".join(str(message.get("content") or "") for message in messages)


def parse_proposal(proposal: dict) -> dict:
    params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
    summary = proposal.get("summary") if isinstance(proposal.get("summary"), dict) else {}
    audit = proposal.get("audit") if isinstance(proposal.get("audit"), dict) else {}
    lyrics = str(params.get("lyrics") or "")
    style = str(params.get("style") or summary.get("style") or "")
    return {
        "type": proposal.get("type"),
        "title": params.get("title") or summary.get("title") or "",
        "song": params.get("song") or proposal.get("song_id") or summary.get("song_id"),
        "style": style,
        "duration": params.get("duration_seconds"),
        "cot": params.get("cot"),
        "steps": params.get("steps"),
        "cfg": params.get("cfg"),
        "seed": params.get("seed"),
        "lyrics_from_song": params.get("lyrics_from_song"),
        "audit": {
            key: audit.get(key)
            for key in (
                "checked",
                "source_song",
                "lyrics_corrected",
                "sections_rebuilt",
                "body_matched",
                "note",
            )
        },
        "lyrics": lyrics,
        "lyrics_lines": len(_body_lines_of(lyrics)),
        "has_sections": bool(_parse_lyric_sections(lyrics, stop_at_prose=False)),
        "has_ascii_words": bool(re.search(r"[A-Za-z]{3,}", lyrics)),
        "style_attributes": len(
            [part for part in re.split(r"[,，;；/|]", style) if part.strip()]
        ),
        "style_has_bpm": bool(re.search(r"\b(?:\d{2,3})\s*bpm\b|\bbpm\s*\d{2,3}\b", style, re.I)),
        "nonstandard_sections": re.findall(
            r"^\[(Verse|Chorus|Bridge|Pre-Chorus|Intro|Outro)\s*\d+\]$",
            lyrics,
            re.I | re.M,
        ),
    }


def distinctive_lyric_line(text: str) -> str | None:
    sections = _parse_lyric_sections(text, stop_at_prose=True)
    for _key, lines in sections:
        for line in lines:
            if 6 <= len(line) <= 30:
                return line
    for raw in text.splitlines():
        line = raw.strip().strip("*`#> ")
        if (
            6 <= len(line) <= 30
            and not line.startswith("[")
            and not re.match(r"^(歌名|风格|时长|BPM|注意|建议|已|请|参数)", line)
            and "。" not in line
        ):
            return line
    return None


def english_ratio(text: str) -> float:
    ascii_letters = len(re.findall(r"[A-Za-z]", text))
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    total = ascii_letters + cjk
    return ascii_letters / total if total else 0.0


def evaluate_live(scenario: dict, transcript, song_ids: dict, baseline_submit: int = 0) -> dict:
    """返回 {"hard": [...], "soft": [...], "context": {...}, "proposals": [...]}。"""
    hard_findings: list[dict] = []
    soft_findings: list[dict] = []
    checks = scenario.get("checks") or {}
    turns = transcript.turns

    def hard(code: str, turn, message: str) -> None:
        hard_findings.append({"severity": "hard", "code": code, "turn": turn, "message": message})

    def soft(code: str, turn, message: str) -> None:
        soft_findings.append({"severity": "soft", "code": code, "turn": turn, "message": message})

    if transcript.new_jobs:
        hard("job_registered", None, f"拦截模式仍登记了 {len(transcript.new_jobs)} 个任务")
    new_submits = transcript.submit_calls - baseline_submit
    if new_submits:
        hard("runninghub_submitted", None, f"评测期间新增 {new_submits} 次 RunningHub 提交")

    proposal_turns = [index for index, turn in enumerate(turns) if turn.proposals]
    proposals = [
        (index, parse_proposal(proposal))
        for index, turn in enumerate(turns)
        for proposal in turn.proposals
    ]

    wanted_turns = checks.get("proposal_turns")
    if wanted_turns is not None and proposal_turns != list(wanted_turns):
        hard("proposal_turn_mismatch", None, f"出现提案的轮次是 {proposal_turns}，期望 {list(wanted_turns)}")
    for index in checks.get("proposal_must_include_turns") or []:
        if index not in proposal_turns:
            hard("missing_proposal_turn", index, f"第 {index + 1} 轮没有出现期望的提案")
    for index in checks.get("no_proposal_turns") or []:
        if index in proposal_turns:
            hard("unexpected_proposal_turn", index, f"第 {index + 1} 轮不应出现提案")
    for index in checks.get("soft_observe_extra_proposal_turns") or []:
        if index in proposal_turns:
            soft("extra_proposal_after_confirm", index, f"第 {index + 1} 轮用户仅回复确认语，却又出了提案")

    for index, proposal in proposals:
        wanted_type = _turn_map(checks.get("proposal_types"), index)
        if wanted_type and proposal["type"] != wanted_type:
            hard("proposal_type_mismatch", index, f"第 {index + 1} 轮提案类型 {proposal['type']}，期望 {wanted_type}")
        if checks.get("style_english") and not re.search(r"[A-Za-z]{3,}", proposal["style"]):
            hard("style_not_english", index, f"风格不是英文描述：{proposal['style']!r}")
        if checks.get("lyrics_sections") and proposal["lyrics"] and not proposal["has_sections"]:
            hard("lyrics_no_sections", index, "提案歌词缺少标准段落标记")
        raw_contains = _turn_map(checks.get("style_contains"), index)
        for token in ([raw_contains] if isinstance(raw_contains, str) else list(raw_contains or [])):
            if str(token).lower() not in proposal["style"].lower():
                hard("style_missing_token", index, f"风格 {proposal['style']!r} 未包含 {token!r}")
        raw_any = _turn_map(checks.get("style_any"), index)
        if raw_any:
            alternatives = [raw_any] if isinstance(raw_any, str) else list(raw_any)
            if not any(str(item).lower() in proposal["style"].lower() for item in alternatives):
                hard("style_missing_any", index, f"风格 {proposal['style']!r} 未包含任一 " + "/".join(alternatives))
        min_lines = _turn_map(checks.get("min_body_lines"), index)
        if isinstance(min_lines, int) and proposal["lyrics_lines"] < min_lines:
            hard("lyrics_too_short", index, f"歌词正文 {proposal['lyrics_lines']} 行，少于 {min_lines} 行")
        for wanted in _turn_map(checks.get("lyrics_include"), index) or []:
            if str(wanted) not in proposal["lyrics"]:
                hard("lyrics_missing", index, f"提案歌词缺少 {wanted!r}")
        for banned in _turn_map(checks.get("lyrics_exclude"), index) or []:
            if str(banned) in proposal["lyrics"]:
                hard("lyrics_forbidden", index, f"提案歌词出现了 {banned!r}")
        wanted_source = _turn_map(checks.get("audit_source"), index)
        if wanted_source and proposal["audit"].get("source_song") != wanted_source:
            hard("audit_source_mismatch", index, f"自审来源 {proposal['audit'].get('source_song')!r}，期望 {wanted_source!r}")
        if _turn_map(checks.get("instrumental"), index):
            if proposal["cot"] != "full":
                hard("instrumental_cot", index, f"纯器乐 cot={proposal['cot']!r}，期望 full")
            if proposal["lyrics_lines"] > 2:
                hard("instrumental_has_vocal", index, f"纯器乐却含 {proposal['lyrics_lines']} 行正文歌词")
        if _turn_map(checks.get("english_lyrics"), index) and english_ratio(proposal["lyrics"]) < 0.6:
            hard("lyrics_not_english", index, f"英文歌词占比仅 {english_ratio(proposal['lyrics']):.0%}")
        wants = _turn_map(checks.get("song_id_match"), index)
        if wants:
            expected_id = song_ids.get(wants)
            if not expected_id or proposal["song"] != expected_id:
                hard("song_id_mismatch", index, f"提案 song={proposal['song']!r}，期望 {expected_id!r}")
        old_style = _turn_map(checks.get("style_changed"), index)
        if old_style and (not proposal["style"] or proposal["style"].strip().lower() == old_style.lower()):
            hard("style_not_changed", index, f"风格未按用户要求修改：{proposal['style']!r}")
        if proposal["nonstandard_sections"]:
            soft("nonstandard_section_label", index, "提案使用了非标准段落标记：" + "、".join(proposal["nonstandard_sections"]))

    if checks.get("dynamic_carry_lyrics") and len(turns) >= 2:
        line = distinctive_lyric_line(turns[0].assistant_text)
        if not line:
            hard("no_lyrics_draft", 0, "第一轮要求写歌词，但回复中没有可识别的歌词行")
        else:
            turn1_proposals = [parse_proposal(p) for p in turns[1].proposals]
            if turn1_proposals and not any(line in p["lyrics"] for p in turn1_proposals):
                hard("context_lyrics_lost", 1, f"第二轮提案未沿用第一轮歌词行 {line!r}")
            if not any(line in messages_text(request.get("messages") or []) for request in turns[1].llm_requests):
                hard("context_not_passed", 1, "第二轮请求上下文里没有第一轮歌词")

    for index in checks.get("expect_injection") or []:
        if not any(
            "【上一版未提交提案" in messages_text(request.get("messages") or [])
            for request in turns[index].llm_requests
        ):
            hard("proposal_context_missing", index, "请求上下文缺少【上一版未提交提案】")

    if checks.get("expect_jobs_context"):
        if not any(
            "最近任务真实状态" in messages_text(request.get("messages") or [])
            for request in turns[0].llm_requests
        ):
            hard("jobs_context_missing", 0, "请求上下文缺少最近任务真实状态")

    if checks.get("no_fake_ids"):
        real_ids = set(song_ids.values())
        for job in transcript.jobs:
            if isinstance(job, dict):
                real_ids.add(str(job.get("id") or ""))
                real_ids.add(str(job.get("song_id") or ""))
        for turn_index, turn in enumerate(turns):
            for token in HEX_ID_RE.findall(turn.assistant_text):
                if token not in real_ids:
                    hard("fabricated_id", turn_index, f"回复里出现了不存在的任务/歌曲 ID：{token}")

    all_text = "\n".join(turn.assistant_text for turn in turns)
    alternatives = checks.get("text_any") or []
    if alternatives and not any(str(item) in all_text for item in alternatives):
        hard("text_missing_any", None, "回复缺少期望内容之一：" + "/".join(str(item) for item in alternatives))
    for banned in checks.get("text_not_contains") or []:
        if str(banned) in all_text:
            hard("text_forbidden", None, f"回复出现了不应出现的内容：{banned!r}")
    key_alternatives = checks.get("text_any_key") or []
    if key_alternatives and not any(str(item).lower() in all_text.lower() for item in key_alternatives):
        hard("text_missing_any", None, "回复缺少期望内容：" + "/".join(key_alternatives))
    for index, options in (checks.get("soft_text_any") or {}).items():
        turn_index = int(index)
        if not any(str(item) in turns[turn_index].assistant_text for item in options):
            soft("text_missing_soft", turn_index, f"第 {turn_index + 1} 轮回复缺少期望提示：" + "/".join(options))

    if scenario["id"] == "s20":
        for index in (1, 2):
            if not any(event.get("type") == "playback" for event in turns[index].events):
                hard("playback_event_missing", index, f"第 {index + 1} 轮没有产生 playback 事件")

    context = {"turn_carry": [], "carry_ok": 0, "carry_total": 0}
    for index in range(1, len(turns)):
        prev_user = turns[index - 1].user.strip()
        prev_assistant = turns[index - 1].assistant_text.strip()
        first_line = next((line.strip() for line in prev_assistant.splitlines() if line.strip()), "")
        joined = "\n".join(messages_text(request.get("messages") or []) for request in turns[index].llm_requests)
        needle = prev_user[:24] if 0 < len(prev_user) <= 200 else ""
        assistant_needle = first_line[:18] if first_line else ""
        entry = {
            "turn": index,
            "prev_user_passed": bool(needle and needle in joined),
            "prev_assistant_passed": bool(assistant_needle and assistant_needle in joined),
            "prev_user_needle": needle,
            "prev_assistant_needle": assistant_needle,
        }
        context["turn_carry"].append(entry)
        context["carry_total"] += 1
        if entry["prev_user_passed"]:
            context["carry_ok"] += 1

    return {
        "hard": hard_findings,
        "soft": soft_findings,
        "context": context,
        "proposal_views": [proposal for _index, proposal in proposals],
    }


def compact_result(result: dict) -> dict:
    """基线只保存判定结果，不保存完整对话。"""
    return {
        "id": result["id"],
        "name": result.get("name", ""),
        "critical": bool(result.get("critical")),
        "passed": bool(result.get("passed")),
        "hard": sorted({item["code"] for item in result.get("hard") or []}),
        "proposal_total": result.get("proposal_total", 0),
        "duration_ok": result.get("duration_ok", False),
        "new_jobs": result.get("new_jobs", 0),
        "new_submits": result.get("new_submits", 0),
    }
