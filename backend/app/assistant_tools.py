from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from pathlib import Path
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.alignment_service import LyricsAlignmentService
from app.archive import MusicArchive, atomic_write_text
from app.job_service import GenerationJobService, JobConflictError, JobNotFoundError, utc_now
from app.library import SongLibrary
from app.lrc import parse_lrc, serialize_lrc
from app.models import CreateGenerationJobRequest, GenerationJob, Song
from app.runninghub_client import RunningHubError
from app.assistant_tool_schemas import TOOL_NAMES, TOOL_SCHEMAS


class ToolError(RuntimeError):
    pass


_NEGATIVE = re.compile(
    r"(?:先|暂时|暂不|不要|不用|不许|别|禁止|无需|不需要|先别|先不|还不能|没有要求)"
    r".{0,10}(?:生成|开始|来一版|来一首|出一版|跑一版|出歌|提交|写歌|写一首|创作)"
    r"|(?:不想要|不想写|不想创作|不要写|不用写|别写|先别写|先不写)"
)
_DISCUSSION = re.compile(
    r"(?:如何|怎么|怎样|方法|步骤|原理|区别|讨论|聊聊|介绍|解释).{0,12}(?:生成|开始|写歌|写一首|创作)"
    r"|(?:生成|开始|写歌|写一首|创作).{0,10}(?:方法|步骤|原理|区别|如何|怎么)"
    r"|教我.{0,10}(?:生成|写歌|写一首|创作)"
)
_POSITIVE = re.compile(
    r"(?:开始生成|直接生成|立即生成|马上生成|生成一首|生成一版|生成这首|生成吧|"
    r"来一版|来一首|出一版|跑一版|开始出歌|提交生成|就这样出|开始吧|"
    r"(?:帮我|给我|为我|替我)(?:(?:写|创作|做)(?:一首|首歌|一版)|一首|首歌)|"
    r"(?:写|创作|做)(?:一首|首歌|一版)|"
    r"我(?:只是|只|就|现在)?(?:想要|要)(?:一首|首歌|一版)|"
    r"(?:重新|再次|再)(?:提交|生成|跑|来|做|写|出)(?:一版|一次|一遍|一首)?|"
    r"重跑(?:一版|一次|一遍)?|"
    r"^开始$|^生成$|^提交$|提交吧|^开始[，。！？!?,；;]|^生成[，。！？!?,；;])"
)
# 只要求歌词草稿：此时只输出歌词，不提交生成任务
_LYRICS_ONLY = re.compile(
    r"(?:先|先给我|先帮我|帮我|给我|替我|来|写|出|发|改|润色|优化|看看|填)"
    r".{0,8}(?:歌词|词)"
    r"|的歌词"
    r"|(?:歌词|词).{0,6}(?:先|看看|一下|发我|给我|写|改|润色|优化)"
)
# 只有真正表示“现在就提交”的词才跳过歌词草稿；单独的“生成/写”只是创作动词，
# 用户说“重新生成一首…帮我写歌词和歌名”时仍应先出草稿等待确认。
_SUBMIT_COMMAND = re.compile(
    r"提交|开始生成|直接生成|立即生成|马上生成|现在就?生成|生成吧|"
    r"来一版|跑一版|出一版|重跑(?:一版|一次|一遍)?|^开始$|^生成$"
)
# 重新计算歌词时间轴属于对齐操作，不是要新的歌词草稿
_ALIGNMENT_INTENT = re.compile(
    r"(?:重算|重新计算|重新算|重新对齐|重新对位|重新匹配)"
    r".{0,12}(?:歌词|词|时间轴|lrc)"
    r"|(?:重新|再次|再)(?:对齐|对位|计算|处理|匹配|跑)"
    r".{0,12}(?:歌词|词|时间轴|lrc)"
    r"|(?:歌词|词|时间轴|lrc)"
    r".{0,12}(?:重新|重算|再次)"
    r"(?:对齐|对位|计算|处理|匹配)"
    r"|歌词对齐|对齐歌词|歌词对位"
)
# 明确提到 LRC / 歌词文件时是在编辑文件，不是要新的歌词草稿
_LRC_EDIT_INTENT = re.compile(r"lrc|歌词文件")


def is_lyrics_only_request(text: str) -> bool:
    """本轮只要歌词草稿，不能提交生成任务。"""
    normalized = " ".join(text.strip().lower().split())
    if not normalized or _ALIGNMENT_INTENT.search(normalized) or _LRC_EDIT_INTENT.search(normalized):
        return False
    if not _LYRICS_ONLY.search(normalized):
        return False
    return not _SUBMIT_COMMAND.search(normalized)


def has_explicit_generation_intent(text: str) -> bool:
    normalized = " ".join(text.strip().lower().split())
    if not normalized or normalized.endswith(("吗？", "吗?", "吗")):
        return False
    if _NEGATIVE.search(normalized) or _DISCUSSION.search(normalized):
        return False
    if not _POSITIVE.search(normalized):
        return False
    if _LYRICS_ONLY.search(normalized) and not _SUBMIT_COMMAND.search(normalized):
        return False
    return True


@dataclass
class ToolContext:
    jobs: GenerationJobService
    library: SongLibrary
    explicit_generation: bool
    generation_request_id: str
    emit: Callable[[dict], None]
    generation_job: GenerationJob | None = None
    # 本轮只确认歌词时，即使模型尝试提交也拒绝
    lyrics_only: bool = False
    alignment: LyricsAlignmentService | None = None
    archive: MusicArchive | None = None


def _dump(model) -> dict:
    return model.model_dump(mode="json")


def _emit_job(ctx: ToolContext, job: GenerationJob) -> None:
    ctx.emit({"type": "generation.updated", "job": _dump(job)})
    ctx.emit({"type": "song.updated", "song": _dump(ctx.library.get(job.song_id))})


def _validation_message(exc: ValidationError) -> str:
    details = []
    for error in exc.errors()[:3]:
        location = ".".join(str(part) for part in error.get("loc") or ())
        message = str(error.get("msg") or "参数无效").removeprefix("Value error, ")
        details.append(f"{location}: {message}" if location else message)
    return "生成参数无效：" + "；".join(details)


def _guess_bpm_from_style(style: str) -> float | None:
    if not style:
        return None
    match = re.search(r"(\d{2,3})\s*BPM", style, re.IGNORECASE)
    if match:
        try:
            value = float(match.group(1))
            if 40 <= value <= 200:
                return value
        except ValueError:
            pass
    return None


def _estimate_safe_duration(lyrics: str, style: str, bpm_hint: float | None = None) -> tuple[float, dict]:
    """按歌词内容和风格硬算最低安全 duration_seconds。

    section 预算按曲风取值（不同歌曲类型差异很大，不准一刀切）：
    - 常规 pop/ballad（有歌词）：Intro 10s + Outro 10s + Pre 每段 8s + Bridge 8s + Chorus 每段 +3s
    - 纯器乐 / 氛围 / 配乐：Intro 18s + Build 15s + Climax 18s + Outro 15s ≈ 66s
    - EDM / Dance / House：Intro 12s + Build 10s + Drop 14s + Breakdown 8s + Drop 2 12s + Outro 10s ≈ 66s
    - 爵士 / Bossa Nova：Intro 8s + Solo×2 各 12s + Head 8s + Outro 6s ≈ 46s

    返回 (safe_seconds, breakdown)，breakdown 用于日志/调试。
    """
    clean = (lyrics or "").strip()
    style_lower = (style or "").lower()

    # 风格关键词判断
    is_edm = any(kw in style_lower for kw in ("edm", "dance", "house", "techno", "trance", "dubstep"))
    is_jazz = any(kw in style_lower for kw in ("jazz", "bossa", "swing", "latin"))
    is_instrumental = (
        any(kw in style_lower for kw in ("instrumental", "纯器乐", "纯音乐", "ambient", "score", "配乐", "cinematic"))
        or (not clean)
    )

    # BPM
    bpm = bpm_hint or _guess_bpm_from_style(style) or 80.0

    # 识别段落标记
    sections: dict[str, int] = {}
    for line in clean.splitlines():
        m = re.match(r"^\[(Intro|Verse|Pre-Chorus|Chorus|Bridge|Outro|Build|Drop|Breakdown|Climax|Solo|Head)\]", line.strip(), re.IGNORECASE)
        if m:
            key = m.group(1).capitalize()
            sections[key] = sections.get(key, 0) + 1

    # 正文行数（只算唱词，不算段落标记和空行）
    body_lines = sum(
        1 for l in clean.splitlines()
        if l.strip() and not re.match(r"^\[[A-Za-z-]+\]", l.strip())
    )

    # 唱歌秒数
    sing_seconds = body_lines * 480.0 / bpm

    # section 预算：按曲风取精确值
    if is_edm:
        section_budget = 66.0  # Intro 12 + Build 10 + Drop 14 + Breakdown 8 + Drop2 12 + Outro 10
        # 如果识别到具体段落标记，补额外量
        if sections.get("Drop", 0) >= 2:
            section_budget += 4.0
    elif is_jazz:
        section_budget = 46.0  # Intro 8 + Solo×2 24 + Head 8 + Outro 6
        # 多段 Solo 加量
        if sections.get("Solo", 0) > 2:
            section_budget += (sections["Solo"] - 2) * 12.0
    elif is_instrumental:
        section_budget = 66.0  # Intro 18 + Build 15 + Climax 18 + Outro 15
        if sections.get("Build", 0) >= 2:
            section_budget += 15.0
    else:
        # 常规 pop/ballad：根据识别到的段落标记精确算
        section_budget = (
            sections.get("Intro", 0) * 10.0
            + sections.get("Outro", 0) * 10.0
            + sections.get("Pre-chorus", 0) * 8.0
            + sections.get("Bridge", 0) * 8.0
            + sections.get("Chorus", 0) * 3.0
        )
        # 如果段落标记缺失（LLM 没写），给合理默认值确保不会太短
        if section_budget == 0:
            section_budget = 32.0  # 默认 Intro+Outro+1×Bridge+2×Chorus 的最小预算

    # 纯器乐唱歌秒数取 0（预算由 section 覆盖）
    if is_instrumental:
        sing_seconds = 0.0

    safety = 12.0  # 安全余量
    safe = sing_seconds + section_budget + safety
    safe = max(60.0, min(300.0, safe))

    breakdown = {
        "style": style,
        "is_edm": is_edm,
        "is_jazz": is_jazz,
        "is_instrumental": is_instrumental,
        "lyrics_body_lines": body_lines,
        "bpm": round(bpm, 1),
        "sections_found": sections,
        "sing_seconds": round(sing_seconds, 1),
        "section_budget": round(section_budget, 1),
        "safety": safety,
        "safe_seconds": round(safe, 1),
    }
    return safe, breakdown


def _generate(args: dict, ctx: ToolContext) -> dict:
    if getattr(ctx, "lyrics_only", False):
        raise ToolError("本轮只确认歌词，未提交生成；请先确认歌词，再明确说“提交”或“开始生成”")
    if not ctx.explicit_generation:
        raise ToolError("本轮用户没有明确生成指令，仅讨论方案，未提交任何付费任务")
    if ctx.generation_job is not None:
        return {
            "ok": True,
            "deduplicated": True,
            "job": _dump(ctx.generation_job),
            "note": "本轮明确指令已登记过任务，未重复提交",
        }
    if not isinstance(args.get("style"), str) or not args["style"].strip():
        raise ToolError("生成参数无效：style 必须是非空英文风格描述")
    payload = dict(args)
    seed = payload.get("seed", secrets.randbelow(2147483648))
    payload.setdefault("duration_seconds", 180)
    payload.setdefault("lyrics", "")
    payload.setdefault("cot", "full")
    payload.setdefault("steps", 32)
    payload.setdefault("cfg", 1.0)
    payload.setdefault("seed", seed)
    payload.setdefault("lm_seed", seed)
    payload.setdefault("abc", "")

    # 后端硬算兜底：根据歌词内容和风格硬算安全时长
    # LLM 给的 duration_seconds 如果不够，自动往上补到安全值；超上限 clamp 到 300
    style_val = str(payload.get("style") or "")
    lyrics_val = str(payload.get("lyrics") or "")
    safe_seconds, breakdown = _estimate_safe_duration(lyrics_val, style_val)
    requested = float(payload["duration_seconds"])
    if requested < safe_seconds - 1:
        # LLM 给的时长不够 → 补到安全值（向上取整，clamp 到上限）
        payload["duration_seconds"] = min(round(safe_seconds, 1), 300.0)
    else:
        payload["duration_seconds"] = round(min(requested, 300.0), 1)

    # 参数完整性校验（不是硬算，是守门）：
    # 只对"明确声明纯器乐/ instrumental"的场景强制要求 lyrics 段落标记模板 + cot=full
    # 不再把 EDM/dance/house 等同纯器乐——这些曲风可以有 vocal 歌词，让 LLM 自己决定
    style_lower = str(payload.get("style") or "").lower()
    lyrics_str = str(payload.get("lyrics") or "")
    body_lines = sum(1 for l in lyrics_str.splitlines() if l.strip() and not l.strip().startswith("["))
    # 明确声明纯器乐的关键词（这些才是真·纯器乐）
    explicit_instrumental = (
        "instrumental" in style_lower
        or "纯器乐" in style_lower
        or "纯音乐" in style_lower
        or (not lyrics_str.strip())  # LLM 自己不写歌词 → 视为纯器乐意图
    )

    if explicit_instrumental and not lyrics_str.strip():
        raise ToolError(
            "你生成的是纯器乐歌曲（lyrics 为空），请在 lyrics 字段填写段落标记模板——"
            "空 lyrics 会让 RunningHub 无法判断 section 边界，大概率在 Outro/Drop 处硬切。"
            "模板示例：\n[Intro]\n[Build-up]\n[Drop]\n[Breakdown]\n[Drop 2]\n[Outro]"
        )
    # 有正文歌词的歌曲（包括 EDM 带 vocal 的情况）不强制 cot=full，让 LLM 选
    if explicit_instrumental and body_lines == 0 and payload.get("cot", "") != "full":
        raise ToolError(
            f"纯器乐歌曲 cot 必须设为 full（当前值: cot={payload.get('cot')}）。"
            "cot=off 会让 RunningHub 忽略段落标记，直接按 duration_seconds 硬切。"
            "请改为 cot=full 后重试。"
        )

    payload["request_id"] = ctx.generation_request_id
    try:
        body = CreateGenerationJobRequest.model_validate(payload)
    except ValidationError as exc:
        raise ToolError(_validation_message(exc)) from exc
    try:
        job = ctx.jobs.create(body)
    except Exception as exc:
        raise ToolError(f"生成任务登记失败：{getattr(exc, 'detail', exc)}") from exc
    ctx.generation_job = job
    _emit_job(ctx, job)
    return {
        "ok": True,
        "deduplicated": False,
        "job": _dump(job),
        "note": "任务已登记并等待 RunningHub 提交；不要承诺已经生成完成，也不要重复提交",
    }


# 失败信息 → 出错环节与可执行建议；按顺序匹配，越具体越靠前
_FAILURE_HINTS: list[tuple[str, str, list[str]]] = [
    ("提交失败", "提交", ["核对 RunningHub API Key、工作流 ID 与账户额度", "确认网络可访问 RunningHub 后重新提交"]),
    ("缺少云端任务号", "提交", ["云端没有返回任务号，需要重新提交"]),
    ("云端查询失败", "查询", ["检查网络与 RunningHub 服务状态", "确认云端任务号有效后再重试"]),
    ("云端查询连续失败", "查询", ["检查网络与 RunningHub 服务状态", "稍后重新提交，避免连续重试"]),
    ("没有节点 41", "结果解析", ["检查 RunningHub 工作流是否输出节点 41 的音频", "修正工作流后重新生成"]),
    ("下载或归档失败", "下载", ["检查磁盘剩余空间与数据目录写权限", "网络恢复后重新提交"]),
    ("生成失败", "云端生成", ["按错误信息调整参数或检查额度后重新提交"]),
]


def _song_titles(ctx: ToolContext) -> dict[str, str]:
    try:
        return {song.id: song.title for song in ctx.library.list()}
    except Exception:
        return {}


def _diagnose_job(job) -> dict:
    message = str(job.status_message or "")
    reason = str(job.error or message or "未知原因")
    if job.status == "succeeded":
        return {"stage": "完成", "reason": "", "retryable": False, "next_actions": ["可以播放或下载成品"]}
    if job.status == "cancelled":
        return {"stage": "已取消", "reason": message, "retryable": True, "next_actions": ["如需成品可重新提交"]}
    if job.status in {"queued", "submitting", "running"}:
        stage = {"queued": "排队", "submitting": "提交", "running": "云端生成"}[job.status]
        return {"stage": stage, "reason": message, "retryable": False, "next_actions": ["等待处理，不要重复提交"]}
    if job.status == "unknown":
        return {
            "stage": "提交",
            "reason": str(job.error or message or "提交结果未知"),
            "retryable": True,
            "next_actions": [
                "先到 RunningHub 控制台核对是否有对应任务",
                "确认云端没有在生成后再重新提交，避免重复扣费",
            ],
        }
    for marker, stage, actions in _FAILURE_HINTS:
        if marker in message:
            return {"stage": stage, "reason": reason, "retryable": True, "next_actions": actions}
    return {"stage": "未知", "reason": reason, "retryable": True, "next_actions": ["按错误信息处理后重新提交"]}


def _job_status_view(job, titles: dict[str, str]) -> dict:
    view = _dump(job)
    view["song_title"] = titles.get(job.song_id, "")
    view["diagnosis"] = _diagnose_job(job)
    return view


def _job_brief(job) -> dict:
    diagnosis = _diagnose_job(job)
    return {
        "job_id": job.id,
        "status": job.status,
        "progress": job.progress,
        "status_message": job.status_message,
        "error": job.error,
        "stage": diagnosis["stage"],
        "retryable": diagnosis["retryable"],
        "next_actions": diagnosis["next_actions"],
        "updated_at": job.updated_at,
    }


def _get_status(args: dict, ctx: ToolContext) -> dict:
    job_id = args.get("job_id")
    song_query = str(args.get("song") or "").strip()
    if job_id:
        try:
            jobs = [ctx.jobs.get(str(job_id))]
        except JobNotFoundError as exc:
            raise ToolError("生成任务不存在") from exc
    elif song_query:
        song = _find_song(song_query, _song_rows(ctx))
        jobs = [job for job in ctx.jobs.list() if job.song_id == song.id][:3]
        if not jobs:
            raise ToolError(f"《{song.title}》没有生成任务记录，可以重新提交")
    else:
        jobs = ctx.jobs.list()[:10]
    titles = _song_titles(ctx)
    for job in jobs:
        ctx.emit({"type": "generation.updated", "job": _dump(job)})
    return {
        "ok": True,
        "jobs": [_job_status_view(job, titles) for job in jobs],
        "note": (
            "先看 diagnosis.stage 说明失败环节，再按 next_actions 给出应对；"
            "按真实状态回答，不要补进度或承诺完成时间"
        ) if jobs else "当前没有生成任务",
    }


def _cancel(args: dict, ctx: ToolContext) -> dict:
    job_id = args.get("job_id")
    if job_id:
        selected = str(job_id)
    else:
        active = next(
            (
                job for job in ctx.jobs.list()
                if job.status in {"queued", "submitting", "running"}
            ),
            None,
        )
        if active is None:
            raise ToolError("当前没有可取消的生成任务")
        selected = active.id
    try:
        job = ctx.jobs.cancel(selected)
    except JobNotFoundError as exc:
        raise ToolError("生成任务不存在") from exc
    except (JobConflictError, RunningHubError) as exc:
        raise ToolError(f"取消失败：{exc}") from exc
    _emit_job(ctx, job)
    return {"ok": True, "job": _dump(job), "note": "取消结果以任务状态为准"}


def _song_rows(ctx: ToolContext) -> list[Song]:
    return ctx.library.list()


def _find_song(query: object, songs: list[Song]) -> Song:
    text = str(query or "").strip()
    playable_or_pending = songs
    if not text or text in {"最新", "最新一首", "最新的一首"}:
        ready = [song for song in playable_or_pending if song.status == "ready"]
        if not ready:
            raise ToolError("暂无可播放歌曲")
        return ready[0]
    if not playable_or_pending:
        raise ToolError("曲库为空")
    index_match = re.fullmatch(r"第\s*(\d{1,2})\s*首", text)
    if index_match:
        index = int(index_match.group(1))
        if not 1 <= index <= len(playable_or_pending):
            raise ToolError(f"列表里只有 {len(playable_or_pending)} 首，没有第 {index} 首")
        return playable_or_pending[index - 1]
    exact = [song for song in playable_or_pending if song.id == text or song.title == text]
    if len(exact) == 1:
        return exact[0]
    hits = [song for song in playable_or_pending if text in song.title]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise ToolError("歌名匹配到多首，请说全名或第几首：" + "、".join(song.title for song in hits[:5]))
    raise ToolError(f"没找到《{text}》；当前曲目：" + "、".join(song.title for song in songs[:8]))


def _play(args: dict, ctx: ToolContext) -> dict:
    song = _find_song(args.get("song"), _song_rows(ctx))
    if song.status != "ready":
        raise ToolError(f"《{song.title}》尚未生成完成，当前不能播放")
    event = {"type": "play", "song_id": song.id}
    ctx.emit({"type": "playback", "event": event})
    return {
        "ok": True,
        "song": _dump(song),
        "playback": event,
        "note": f"已发送《{song.title}》播放事件，实际播放状态以播放器为准",
    }


def _stop(ctx: ToolContext) -> dict:
    event = {"type": "stop"}
    ctx.emit({"type": "playback", "event": event})
    return {"ok": True, "playback": event, "note": "已发送停止播放事件"}


def _latest_jobs_by_song(ctx: ToolContext) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for job in ctx.jobs.list():
        latest.setdefault(job.song_id, _job_brief(job))
    return latest


def _song_info(args: dict, ctx: ToolContext) -> dict:
    songs = _song_rows(ctx)
    if not songs:
        return {"ok": True, "count": 0, "songs": [], "note": "曲库为空"}
    latest_jobs = _latest_jobs_by_song(ctx)
    if not str(args.get("song") or "").strip():
        return {
            "ok": True,
            "count": len(songs),
            "songs": [
                {**_dump(song), "generation": latest_jobs.get(song.id)}
                for song in songs[:20]
            ],
            "note": "第 1 首是最新的，只回答用户问到的真实字段；generation 是该歌最近一次任务状态",
        }
    song = _find_song(args.get("song"), songs)
    return {
        "ok": True,
        "song": {**_dump(song), "generation": latest_jobs.get(song.id)},
        "note": "只按真实字段回答；失败原因与应对见 generation",
    }


def _regenerate(args: dict, ctx: ToolContext) -> dict:
    if getattr(ctx, "lyrics_only", False):
        raise ToolError("本轮只确认歌词，未提交重新生成任务")
    if not ctx.explicit_generation:
        raise ToolError("本轮用户没有明确的重新生成指令，未提交任何付费任务")
    song = _find_song(args.get("song"), _song_rows(ctx))
    try:
        job = ctx.jobs.regenerate(song.id)
    except JobNotFoundError as exc:
        raise ToolError(
            f"《{song.title}》没有生成任务记录，无法沿用原参数重新生成；可以按新歌重新提交"
        ) from exc
    except Exception as exc:
        raise ToolError(f"重新生成失败：{getattr(exc, 'detail', exc)}") from exc
    ctx.generation_job = job
    _emit_job(ctx, job)
    return {
        "ok": True,
        "job": _dump(job),
        "title": job.request.title,
        "note": (
            f"已用新歌名《{job.request.title}》重新提交，旧歌曲保持不变；"
            "新版本生成完成后会作为独立歌曲出现在曲库，不要和旧版本混为一首"
        ),
    }


def _retry_alignment(args: dict, ctx: ToolContext) -> dict:
    if ctx.alignment is None:
        raise ToolError("当前版本未启用歌词对齐服务，无法重新计算歌词")
    song = _find_song(args.get("song"), _song_rows(ctx))
    if song.status != "ready":
        raise ToolError(f"《{song.title}》尚未生成完成，暂时无法重新对齐歌词")
    if song.lyrics_status == "processing":
        raise ToolError(f"《{song.title}》的歌词正在对齐中，请等待完成后再重试")
    try:
        queued = ctx.alignment.retry(song.id)
    except (OSError, ValueError) as exc:
        raise ToolError(f"《{song.title}》重新对齐失败：{exc}") from exc
    refreshed = ctx.library.get(song.id)
    ctx.emit({"type": "song.updated", "song": _dump(refreshed)})
    return {
        "ok": True,
        "queued": queued,
        "song": _dump(refreshed),
        "note": (
            f"已重新排队对齐《{song.title}》的歌词，请等待本地对齐完成。"
            "若完成后仍为估算，说明真实识别覆盖率不足，界面会提示“歌词对齐未达标”，"
            "不要声称已真实对齐；可建议读取 LRC 手动调整或改用更大的对齐模型。"
            if queued
            else f"《{song.title}》的歌词已在对齐队列中，无需重复提交"
        ),
    }


def _lrc_file(ctx: ToolContext, song: Song) -> Path:
    if ctx.archive is None:
        raise ToolError("当前版本未启用本地曲库写入能力")
    if song.status != "ready":
        raise ToolError(f"《{song.title}》尚未生成完成，暂时无法读取或修改歌词")
    target = ctx.archive.song_dir(song.id)
    manifest = ctx.archive.read_manifest(target)
    audio_name = manifest.get("audio")
    if (
        not isinstance(audio_name, str)
        or Path(audio_name).name != audio_name
        or Path(audio_name).suffix.lower() != ".mp3"
    ):
        raise ToolError(f"《{song.title}》的歌曲清单中音频路径无效")
    return target / Path(audio_name).with_suffix(".lrc")


def _get_lrc(args: dict, ctx: ToolContext) -> dict:
    song = _find_song(args.get("song"), _song_rows(ctx))
    path = _lrc_file(ctx, song)
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError as exc:
        raise ToolError(f"读取《{song.title}》歌词失败：{exc}") from exc
    return {
        "ok": True,
        "song": _dump(song),
        "lrc": text,
        "line_count": len([line for line in text.splitlines() if line.strip()]),
        "note": "lrc 为空表示还没有歌词文件；修改时保持 [mm:ss.xx] 时间戳格式",
    }


def _update_lrc(args: dict, ctx: ToolContext) -> dict:
    text = args.get("lrc")
    if not isinstance(text, str) or not text.strip():
        raise ToolError("LRC 不能为空，未写入任何内容")
    if len(text) > 50000:
        raise ToolError("LRC 文本过长，未写入任何内容")
    song = _find_song(args.get("song"), _song_rows(ctx))
    path = _lrc_file(ctx, song)
    try:
        lines = parse_lrc(text)
    except ValueError as exc:
        raise ToolError(f"LRC 格式无效：{exc}") from exc
    status = "estimated" if any(line["estimated"] for line in lines) else "ready"
    try:
        atomic_write_text(path, serialize_lrc(lines))
        ctx.archive.record_lyrics(
            song.id,
            status,
            updated_at=utc_now(),
            lines=lines,
            error=None,
            lrc_name=path.name,
        )
    except (OSError, ValueError) as exc:
        raise ToolError(f"写入《{song.title}》歌词失败：{exc}") from exc
    refreshed = ctx.library.get(song.id)
    ctx.emit({"type": "song.updated", "song": _dump(refreshed)})
    return {
        "ok": True,
        "song": _dump(refreshed),
        "line_count": len(lines),
        "status": status,
        "note": (
            f"已保存《{song.title}》的歌词文件（{len(lines)} 行，状态 {status}）"
            "；状态仅供参考，不要声称做了语音识别对齐"
        ),
    }


def execute_tool(name: str, arguments: str, ctx: ToolContext) -> tuple[bool, dict]:
    if name not in TOOL_NAMES:
        return False, {"ok": False, "error": f"未知工具：{name}"}
    try:
        args = json.loads(arguments) if arguments.strip() else {}
    except ValueError:
        return False, {"ok": False, "error": "工具参数不是合法 JSON，未执行任何操作"}
    if not isinstance(args, dict):
        return False, {"ok": False, "error": "工具参数必须是 JSON 对象，未执行任何操作"}
    try:
        if name == "generate_music":
            return True, _generate(args, ctx)
        if name == "regenerate_song":
            return True, _regenerate(args, ctx)
        if name == "get_status":
            return True, _get_status(args, ctx)
        if name == "cancel_generation":
            return True, _cancel(args, ctx)
        if name == "play_song":
            return True, _play(args, ctx)
        if name == "stop_playback":
            return True, _stop(ctx)
        if name == "retry_lyrics_alignment":
            return True, _retry_alignment(args, ctx)
        if name == "get_song_lrc":
            return True, _get_lrc(args, ctx)
        if name == "update_song_lrc":
            return True, _update_lrc(args, ctx)
        return True, _song_info(args, ctx)
    except ToolError as exc:
        return False, {"ok": False, "error": str(exc)}
    except Exception as exc:
        return False, {"ok": False, "error": f"工具执行失败：{getattr(exc, 'detail', exc)}"}
