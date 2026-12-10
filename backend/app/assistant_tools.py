from __future__ import annotations

import json
import os
import re
import secrets
from collections.abc import Callable
from pathlib import Path
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.alignment_service import LyricsAlignmentService
from app.archive import LYRICS_LOCK, MusicArchive, atomic_write_text
from app.job_service import GenerationJobService, JobConflictError, JobNotFoundError, utc_now
from app.library import SongLibrary
from app.lrc import parse_lrc, serialize_lrc
from app.models import CreateGenerationJobRequest, GenerationJob, Song
from app.runninghub_client import RunningHubError
from app.assistant_tool_schemas import TOOL_NAMES, TOOL_SCHEMAS
from app.assistant_guards import context_budget_issue, validate_generation_contract
from app.yue2_engine import MAX_SEQ_TOKENS


def _extend_cancel_schema() -> None:
    """cancel_generation 增加可选 song 参数，便于按歌名或歌曲 ID 精确取消。"""
    for tool in TOOL_SCHEMAS:
        function = tool.get("function") or {}
        if function.get("name") != "cancel_generation":
            continue
        parameters = function.setdefault("parameters", {})
        properties = parameters.setdefault("properties", {})
        properties["song"] = {
            "type": "string",
            "description": (
                "可选：歌名、歌曲 ID 或第 N 首。提供后只取消该歌曲的活动任务；"
                "匹配到多首或没有活动任务时不会取消，并提示改用歌曲 ID"
            ),
        }


_extend_cancel_schema()


def duration_cap() -> float:
    """生产固定 300 秒；测试模式可用环境变量缩短，便于跑完整真实链路。"""
    raw = os.environ.get("YUE2_TEST_DURATION_SECONDS", "").strip()
    try:
        value = float(raw) if raw else 300.0
    except ValueError:
        value = 300.0
    return max(15.0, min(300.0, value))


class ToolError(RuntimeError):
    def __init__(self, message: str, *, code: str = "tool_error", retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable




TOOL_STATES = {
    "none",
    "draft",
    "confirmation_required",
    "queued",
    "running",
    "succeeded",
    "failed",
}
_JOB_STATE = {
    "queued": "queued",
    "submitting": "queued",
    "running": "running",
    "succeeded": "succeeded",
    "failed": "failed",
    "cancelled": "failed",
    "unknown": "failed",
}


def _first_job(result: dict) -> dict | None:
    job = result.get("job")
    if isinstance(job, dict):
        return job
    jobs = result.get("jobs")
    if isinstance(jobs, list):
        for item in jobs:
            if isinstance(item, dict):
                return item
    return None


def _derive_state(result: dict, ok: bool) -> str:
    job = _first_job(result)
    if isinstance(job, dict):
        status = str(job.get("status") or "")
        return _JOB_STATE.get(status, "succeeded" if ok else "failed")
    return "succeeded" if ok else "failed"


def _derive_summary(name: str, result: dict, ok: bool, state: str) -> str:
    if not ok:
        return str(result.get("error") or "工具执行失败")
    job = _first_job(result)
    if isinstance(job, dict) and name in {"generate_music", "regenerate_song", "cancel_generation"}:
        request = job.get("request")
        title = str(request.get("title") or "") if isinstance(request, dict) else ""
        status = str(job.get("status") or "")
        if name == "cancel_generation":
            return f"已取消任务，状态 {status}" if status else "已取消任务"
        action = "已登记重新生成任务" if name == "regenerate_song" else "已登记生成任务"
        return f"{action}《{title}》，状态 {status}" if title else f"{action}，状态 {status}"
    jobs = result.get("jobs")
    if isinstance(jobs, list):
        return f"已读取 {len(jobs)} 个任务真实状态" if jobs else "当前没有生成任务"
    if name == "play_song":
        song = result.get("song")
        title = str(song.get("title") or "") if isinstance(song, dict) else ""
        return f"已发送《{title}》播放事件" if title else "已发送播放事件"
    if name == "stop_playback":
        return "已发送停止播放事件"
    if name == "get_song_lrc":
        song = result.get("song")
        title = str(song.get("title") or "") if isinstance(song, dict) else ""
        return f"已读取《{title}》歌词（{result.get('line_count', 0)} 行）"
    if name == "update_song_lrc":
        song = result.get("song")
        title = str(song.get("title") or "") if isinstance(song, dict) else ""
        return f"已保存《{title}》歌词（{result.get('line_count', 0)} 行）"
    if name == "get_song_info":
        song = result.get("song")
        if isinstance(song, dict):
            return f"已读取《{song.get('title', '')}》的真实信息"
        return f"已读取曲库信息（{result.get('count', 0)} 首）"
    if name == "retry_lyrics_alignment":
        song = result.get("song")
        title = str(song.get("title") or "") if isinstance(song, dict) else ""
        if result.get("queued"):
            return f"已重新排队对齐《{title}》的歌词" if title else "已重新排队歌词对齐"
        return f"《{title}》的歌词已在对齐队列中" if title else "歌词已在对齐队列中"
    return "操作完成"


def _derive_hint(name: str, result: dict, ok: bool, state: str) -> str:
    if state == "confirmation_required":
        return "先向用户说明尚未提交，请其核对参数后点击「开始生成」按钮（也可回复确认词）"
    if not ok:
        return "如实说明失败原因，按提示修正后再说，不要原样立即重试"
    if name in {"generate_music", "regenerate_song"}:
        return "任务已登记但未完成，可用 get_status 查询真实进度，不要重复提交"
    if name == "get_status":
        return "按 diagnosis.stage 与 next_actions 说明失败环节和下一步"
    if name in {"play_song", "stop_playback"}:
        return "实际播放状态以播放器为准"
    return "只基于真实返回结果回答，不要补充未提供的信息"


def _apply_contract(name: str, result: dict, ok: bool) -> dict:
    if not isinstance(result, dict):
        result = {"ok": ok}
    result.setdefault("ok", ok)
    state = str(result.get("state") or "")
    if state not in TOOL_STATES:
        state = _derive_state(result, ok)
        result["state"] = state
    result.setdefault("summary", _derive_summary(name, result, ok, state))
    result.setdefault("hint", _derive_hint(name, result, bool(ok), state))
    if "retryable" not in result:
        if not ok:
            result["retryable"] = state != "confirmation_required"
        elif state == "failed":
            job = _first_job(result)
            diagnosis = job.get("diagnosis") if isinstance(job, dict) else None
            result["retryable"] = bool(diagnosis.get("retryable")) if isinstance(diagnosis, dict) else True
        else:
            result["retryable"] = False
    if (
        not ok
        and result.get("retryable")
        and name in {"generate_music", "regenerate_song"}
    ):
        result["hint"] = (
            "请按错误提示修正参数后立即重新调用本工具；"
            "不要先让用户补充本应由你补全的歌词/风格。"
        )
    return result


_NEGATIVE = re.compile(
    r"(?:先|暂时|暂不|不要|不用|不许|别|禁止|无需|不需要|先别|先不|还不能|没有要求)"
    r".{0,10}(?:生成|开始|来一版|来一首|出一版|跑一版|跑|出歌|提交|写歌|写一首|创作)"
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
    r"跑吧|开跑|跑起来|直接跑|现在跑|就按这个跑|"
    r"就用这版跑|用这版跑|按这版跑|就按这版跑|照这版跑|"
    r"就按这版生成|按这版生成|用这版生成|照这版生成|"
    r"就用这个跑|用这个跑|按这个跑|"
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
    r"来一版|跑一版|出一版|重跑(?:一版|一次|一遍)?|跑吧|开跑|"
    r"就用这版跑|用这版跑|按这版跑|就按这版跑|照这版跑|"
    r"就按这版生成|按这版生成|用这版生成|照这版生成|"
    r"就用这个跑|用这个跑|按这个跑|^开始$|^生成$"
)
# 上一轮助手明确请求确认后，用户用“好/可以/跑吧/提交吧”等短句同意也算明确指令
_AFFIRMATIVE = re.compile(
    r"^(?:好|好的|好呀|行|行的|可以|可以呀|嗯+|ok|okay|没问题|就这样|就这|"
    r"跑|跑吧|开跑|跑起来|直接跑|干|干吧|搞|搞吧|整|整吧|冲|冲吧|来|来吧|上吧|"
    r"开始|开始吧|提交|提交吧|生成|生成吧|发|发吧|做吧|写吧|安排)"
    r"[\s!！。.,，、~～]*$"
)
_CONFIRM_REQUEST = re.compile(
    r"(?:说|回复|回我|告诉我|确认)[^。！？!?\n]{0,16}(?:跑吧|提交|开始|生成|开跑|确认)"
    r"|(?:确认|同意|确定)后?(?:我)?(?:就|再|马上)?(?:提交|开始生成|重新提交|重跑|开跑)"
    r"|(?:要不要|需不需要|要)(?:我|帮你)?[^。！？!?\n]{0,20}(?:提交|重新提交|生成|重跑)"
    r"|(?:你|您)说[^。！？!?\n]{0,16}(?:我就|再)(?:提交|生成|跑)"
)
# 多首连发：助手上一轮承诺“点完就出第 N 首”，用户只回“继续/下一首”也是明确的下一首生成指令
_NEXT_SONG_REQUEST = re.compile(
    r"^(?:继续|接着|下一首|下一曲|再下一首|继续下一首|接着下一首|再来一首|再来一版)"
    r"[\s。！!,.，、~～]*$"
)
_NEXT_SONG_PROMISE = re.compile(
    r"(?:出|生成|准备|开始|做)(?:第\s*\d+\s*首|下一首|下一曲)"
)
# 软件使用/设置/技术问题不是歌词草稿请求
_HELP_INTENT = re.compile(
    r"(?:怎么|如何|怎样|在哪|哪里|为什么|是什么|什么意思|区别|特点|能不能|可以吗|是否|哪些|"
    r"设置|配置|填写|填什么|获取|获得|申请|注册|教程|操作|功能|界面|按钮|"
    r"api|密钥|key|url|模型|对齐|时间轴|lrc|桌面歌词|cuda|cpu|算力|本地|云端|"
    r"限制|上限|最长|最短|最大|费用|收费|额度|安装|卸载|数据目录|端口|日志)"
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
# 用户要求“先出歌词 / 先给我看歌词”：只要出现这种意图，本轮一律只出歌词草稿，
# 绝不提交生成任务——即使用户同一句还带了“生成吧/提交”，也要等下一轮明确确认。
_LYRICS_FIRST_INTENT = re.compile(
    r"先[^\n。！？!?，,；;]{0,14}(?:歌词|词)"
    r"|(?:歌词|词)[^\n。！？!?，,；;]{0,10}先"
)


def is_lyrics_only_request(text: str) -> bool:
    """本轮只要歌词草稿，不能提交生成任务。"""
    normalized = " ".join(text.strip().lower().split())
    if not normalized:
        return False
    if _HELP_INTENT.search(normalized):
        return False
    if _ALIGNMENT_INTENT.search(normalized) or _LRC_EDIT_INTENT.search(normalized):
        return False
    # 只要用户要“先出/先看歌词”，本轮只出草稿，同句带提交口令也不提交
    if _LYRICS_FIRST_INTENT.search(normalized):
        return True
    if not _LYRICS_ONLY.search(normalized):
        return False
    return not _SUBMIT_COMMAND.search(normalized)


def has_explicit_generation_intent(
    text: str, previous_assistant_text: str | None = None
) -> bool:
    normalized = " ".join(text.strip().lower().split())
    if not normalized or normalized.endswith(("吗？", "吗?", "吗")):
        return False
    if _NEGATIVE.search(normalized) or _DISCUSSION.search(normalized):
        return False
    if _POSITIVE.search(normalized):
        # 用户要“先出/先看歌词”时，即便同句有提交口令，也不算明确生成指令
        if _LYRICS_FIRST_INTENT.search(normalized):
            return False
        if _LYRICS_ONLY.search(normalized) and not _SUBMIT_COMMAND.search(normalized):
            return False
        return True
    previous = " ".join((previous_assistant_text or "").strip().lower().split())
    # 助手上一轮承诺“点完就出第 N 首”，用户回“继续/下一首”时视为明确的下一首生成
    if _NEXT_SONG_REQUEST.fullmatch(normalized):
        return bool(previous and _NEXT_SONG_PROMISE.search(previous))
    # 助手刚请求过确认，用户回“好/可以/跑吧”等短句也是明确同意
    if len(normalized) > 12 or not _AFFIRMATIVE.fullmatch(normalized):
        return False
    return bool(previous and _CONFIRM_REQUEST.search(previous))


@dataclass
class ToolContext:
    jobs: GenerationJobService
    library: SongLibrary
    explicit_generation: bool
    generation_request_id: str
    emit: Callable[[dict], None]
    # 当前工具调用 ID：同一轮里不同提案据此派生各自稳定的幂等键
    tool_call_id: str = ""
    generation_job: GenerationJob | None = None
    alignment: LyricsAlignmentService | None = None
    archive: MusicArchive | None = None
    # 生成前自审用：当前用户输入、上一轮助手文本、以及近期对话拼接文本
    user_text: str = ""
    previous_assistant_text: str | None = None
    conversation_text: str = ""
    # 本轮模型已生成的回复文本，用于校验工具参数与回复中展示的歌词是否一致
    current_assistant_text: str = ""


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


# ── 生成前自审：核对歌词是否为用户引用歌曲的最新 LRC 版本 ──────────────
# 段落标记（[Verse]/[Chorus] 等）与 LRC 时间戳都形如 [xxx]，统一用这个识别
_SECTION_MARKER = re.compile(r"^\[[^\]]+\]$")
# LRC 估算行会带【估算】前缀，比对/重建正文时去掉，避免写进新生成的歌词
_ESTIMATED_PREFIX = re.compile(r"^【估算】")
# 对话中引用歌曲的两种形式：歌曲 ID（最精确）或《歌名》
_SONG_ID_REF = re.compile(r"歌曲\s*ID[：:]\s*([0-9a-fA-F]{8,})")
_SONG_TITLE_REF = re.compile(r"《([^》\n]{1,60})》")
_LYRICS_MENTION = re.compile(r"歌词|lrc", re.IGNORECASE)
# 当前轮（用户输入 + 上一轮助手）是否表达了“用某首歌的歌词来生成”的意图
_SOURCE_INTENT = re.compile(
    r"(?:用|使用|采用|沿用|复用|用回|按|根据|依照|依据|以|拿|取|读取|读|照着|参考)"
    r"[^。！？!?\n]{0,16}(?:歌词|lrc)"
    r"|(?:歌词|lrc)[^。！？!?\n]{0,10}(?:来|去|生成|做|写|出|跑)",
    re.IGNORECASE,
)
# 否定/纠正表述：即使包含“歌词”也不能当作沿用歌词的意图
_SOURCE_NEGATION = re.compile(
    r"不要|不用|别用|别按|别参考|不参考|无需|不需|不必|不按|"
    r"不是|不对|有误|错了|错误|改成新|换成新|重新写|新写|全新"
)
# 用户用“上次/那一首”等指代时，才允许从整段对话回退寻找歌名
_PREVIOUS_SONG_REF = re.compile(r"上次|上一首|上一个|刚才|前面|之前|这首|那首|该歌|同一首")
_CLAUSE_SPLIT = re.compile(r"[。！？!?，,；;\n]")


def _normalize_lyric_line(text: str) -> str:
    return _ESTIMATED_PREFIX.sub("", (text or "").strip()).strip()


def _body_lines_of(lyrics: str) -> list[str]:
    """从生成用歌词（含 [Verse] 等标记）里抽出正文行，用于和 LRC 比对。"""
    out: list[str] = []
    for raw in (lyrics or "").splitlines():
        stripped = raw.strip()
        if not stripped or _SECTION_MARKER.fullmatch(stripped):
            continue
        normalized = _normalize_lyric_line(stripped)
        if normalized:
            out.append(normalized)
    return out


def _rebuild_lyrics_with_source_body(submitted: str, source_body: list[str]) -> str:
    """用来源 LRC 的正文替换 submitted 里的正文行，保留原有的段落标记与空行结构。"""
    out: list[str] = []
    remaining = list(source_body)
    for raw in (submitted or "").splitlines():
        stripped = raw.strip()
        if not stripped:
            out.append("")
        elif _SECTION_MARKER.fullmatch(stripped):
            out.append(stripped)
        elif remaining:
            out.append(remaining.pop(0))
    # 来源 LRC 比传入歌词多出来的正文行补到末尾，保证不丢词
    out.extend(remaining)
    return "\n".join(out)


def _read_source_lrc_body(ctx: ToolContext, song: Song) -> list[str]:
    """读取某首歌磁盘上当前最新的 LRC，去掉时间戳与【估算】前缀，返回正文行。"""
    path = _lrc_file(ctx, song)  # 未启用归档或歌曲未完成会抛 ToolError
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError as exc:
        raise ToolError(f"读取《{song.title}》歌词失败：{exc}") from exc
    if not text.strip():
        raise ToolError(f"《{song.title}》还没有歌词文件（LRC 为空）")
    try:
        lines = parse_lrc(text)
    except ValueError as exc:
        raise ToolError(f"《{song.title}》的 LRC 格式无效：{exc}") from exc
    body: list[str] = []
    for line in lines:
        normalized = _normalize_lyric_line(str(line.get("text") or ""))
        if normalized:
            body.append(normalized)
    if not body:
        raise ToolError(f"《{song.title}》的 LRC 没有可唱正文")
    return body


def _source_job_lyrics(ctx: ToolContext, song: Song) -> str:
    """读取某首歌最近一次生成任务提交的原始歌词（通常带段落标记）。"""
    try:
        jobs = [job for job in ctx.jobs.list() if job.song_id == song.id]
        if not jobs:
            return ""
        latest = max(jobs, key=lambda job: job.created_at)
        return str(latest.request.lyrics or "")
    except Exception:
        return ""


def _structured_section_template(text: str) -> list[tuple[str, int]]:
    """保留原始段落标签与每段正文行数，供 LRC 复用重建结构。"""
    template: list[list[Any]] = []
    current: list[Any] | None = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        marker = _SECTION_LINE.fullmatch(line)
        if marker:
            key = _section_key(marker.group(1))
            if key in _ALLOWED_SECTIONS:
                current = [marker.group(1).strip(), 0]
                template.append(current)
            else:
                current = None
            continue
        if current is None:
            continue
        if _normalize_lyric_line(line):
            current[1] += 1
    return [(str(label), int(count)) for label, count in template if count > 0]


def _rebuild_lyrics_from_template(
    template: list[tuple[str, int]], body: list[str]
) -> str:
    """用旧提交歌词的段落结构承载最新 LRC 正文；行数不一致时按段落比例分配。"""
    total = sum(count for _, count in template)
    if not template or total <= 0 or not body:
        return ""
    counts = [count for _, count in template]
    if total != len(body):
        counts = []
        remaining = len(body)
        sections = len(template)
        for index, (_, count) in enumerate(template):
            left = sections - index - 1
            if index == sections - 1:
                allocated = remaining
            else:
                allocated = max(1, round(count / total * len(body)))
                allocated = min(allocated, max(0, remaining - left))
            counts.append(allocated)
            remaining -= allocated
        if remaining > 0 and counts:
            largest = max(range(len(counts)), key=lambda i: counts[i])
            counts[largest] += remaining
    out: list[str] = []
    position = 0
    for (label, _), count in zip(template, counts):
        if count <= 0:
            continue
        out.append(f"[{label}]")
        out.extend(body[position : position + count])
        position += count
        out.append("")
    if position < len(body):
        out.extend(body[position:])
    return "\n".join(out).strip()


def build_lyrics_reuse_briefing(ctx: ToolContext) -> str | None:
    """把“旧提交歌词（带标记）+ 最新 LRC 正文”注入上下文，让模型自行合并结构。"""
    try:
        query = _detect_source_song_query(ctx)
        if not query:
            return None
        song = _find_song(query, _song_rows(ctx))
        old_lyrics = _source_job_lyrics(ctx, song)
        if not _parse_lyric_sections(old_lyrics, stop_at_prose=False):
            return None
        body = _read_source_lrc_body(ctx, song)
    except Exception:
        return None
    old_text = old_lyrics.strip()
    body_text = "\n".join(body)
    if len(old_text) > 4000:
        old_text = old_text[:4000] + "\n…（已截断）"
    if len(body_text) > 4000:
        body_text = body_text[:4000] + "\n…（已截断）"
    return (
        "【LRC 歌词重建材料（必须自行对照）】\n"
        f"用户要求沿用《{song.title}》的最新 LRC。LRC 只有时间戳，没有段落标记；"
        "直接提交 LRC 正文会丢失主歌/副歌结构。\n"
        "请对照下面两份材料：保留原提交歌词的段落标记与顺序，"
        "用最新 LRC 正文替换对应段落里的歌词行，合并成完整歌词后，"
        "再把合并结果放进 regenerate_song 的 lyrics 参数"
        "（同时传 lyrics_from_song 或歌曲 ID）。不要只传 LRC 正文。\n\n"
        f"原提交歌词（带段落标记）：\n{old_text}\n\n"
        f"最新 LRC 正文（按时间顺序，共 {len(body)} 行）：\n{body_text}"
    )


def _source_intent_clause(text: str) -> str | None:
    """返回第一个“明确要求沿用歌词”的分句；带否定的分句直接跳过。"""
    for clause in _CLAUSE_SPLIT.split(text or ""):
        clause = clause.strip()
        if not clause or _SOURCE_NEGATION.search(clause):
            continue
        if _SOURCE_INTENT.search(clause):
            return clause
    return None


def _song_ref_in(text: str) -> str | None:
    ids = _SONG_ID_REF.findall(text or "")
    if ids:
        return ids[-1]
    titles = _SONG_TITLE_REF.findall(text or "")
    if titles:
        return titles[-1]
    return None


def _detect_source_song_query(ctx: ToolContext) -> str | None:
    """从对话上下文推断用户是否要求沿用某首歌的歌词；返回歌名或歌曲 ID。"""
    user_text = getattr(ctx, "user_text", "") or ""
    previous = getattr(ctx, "previous_assistant_text", None) or ""
    conversation = getattr(ctx, "conversation_text", "") or ""

    clause = _source_intent_clause(user_text)
    intent_text = user_text
    if clause is None:
        # 只有用户用很短的确认/生成口令回复时，才参考上一轮助手的歌词上下文
        normalized = " ".join(user_text.strip().lower().split())
        if len(normalized) <= 12 and (
            _AFFIRMATIVE.fullmatch(normalized) or _SUBMIT_COMMAND.search(normalized)
        ):
            clause = _source_intent_clause(previous)
            intent_text = previous
    if clause is None or not _LYRICS_MENTION.search(clause):
        return None

    ref = _song_ref_in(clause)
    if ref:
        return ref
    # 分句里没有歌名时，优先从当前意图文本找 ID，再找歌名
    ids = _SONG_ID_REF.findall(intent_text + "\n" + conversation)
    if ids:
        return ids[-1]
    ref = _song_ref_in(intent_text)
    if ref:
        return ref
    # 只有“上次/那一首”等明确指代，才从整段对话回退到最近提到的歌曲
    if _PREVIOUS_SONG_REF.search(clause):
        return _song_ref_in(conversation)
    return None


def _audit_lyrics_payload(
    args: dict, ctx: ToolContext, current_lyrics: str
) -> tuple[dict, str]:
    """生成前自审歌词来源。

    优先使用 args["lyrics_from_song"] 显式指定的来源；未指定时从对话上下文兜底识别。
    找到来源后读取其磁盘上最新 LRC，与传入歌词正文逐行比对：
    - 一致 → 放行；
    - 不一致 → 自动改用 LRC 里的最新歌词（保留传入歌词的段落标记）。
    显式指定来源但读不到 LRC 时抛 ToolError，阻止用错误歌词生成。

    返回 (audit 报告, 应使用的最终歌词文本)。会从 args 中弹出 lyrics_from_song，
    避免它进入 CreateGenerationJobRequest（该模型 extra=forbid）。
    """
    audit: dict[str, Any] = {
        "checked": False,
        "source_song": None,
        "source_song_id": None,
        "source_line_count": 0,
        "submitted_line_count": 0,
        "body_matched": None,
        "lyrics_corrected": False,
        "sections_rebuilt": None,
        "duration_enforced": True,
        "issues": [],
        "note": "",
    }
    explicit_query = args.pop("lyrics_from_song", None)
    source_song: Song | None = None
    explicit = False
    if isinstance(explicit_query, str) and explicit_query.strip():
        explicit = True
        try:
            source_song = _find_song(explicit_query.strip(), _song_rows(ctx))
        except ToolError as exc:
            audit["issues"].append(str(exc))
            raise ToolError(
                f"生成前自审失败：lyrics_from_song 指定的《{explicit_query}》找不到"
            ) from exc
    else:
        detected = _detect_source_song_query(ctx)
        if detected:
            try:
                source_song = _find_song(detected, _song_rows(ctx))
            except ToolError:
                source_song = None  # 兜底识别失败不阻断正常生成

    if source_song is None:
        audit["note"] = "未识别到歌词来源歌曲，按传入歌词生成"
        return audit, current_lyrics

    audit["checked"] = True
    audit["source_song"] = source_song.title
    audit["source_song_id"] = source_song.id
    try:
        source_body = _read_source_lrc_body(ctx, source_song)
    except ToolError as exc:
        if explicit:
            raise
        audit["issues"].append(f"无法读取《{source_song.title}》的 LRC：{exc}")
        audit["note"] = f"无法核对《{source_song.title}》的歌词，按传入歌词生成"
        return audit, current_lyrics

    submitted_body = _body_lines_of(current_lyrics)
    submitted_has_sections = bool(
        _parse_lyric_sections(current_lyrics, stop_at_prose=False)
    )
    old_lyrics = _source_job_lyrics(ctx, source_song)
    section_template = _structured_section_template(old_lyrics)
    audit["source_line_count"] = len(source_body)
    audit["submitted_line_count"] = len(submitted_body)
    if submitted_body == source_body:
        audit["body_matched"] = True
        if submitted_has_sections:
            audit["sections_rebuilt"] = "llm"
            audit["note"] = (
                f"歌词正文与《{source_song.title}》最新 LRC 一致（{len(source_body)} 行），"
                "且保留了段落结构，自审通过"
            )
            return audit, current_lyrics
        if section_template:
            rebuilt = _rebuild_lyrics_from_template(section_template, source_body)
            if rebuilt:
                audit["sections_rebuilt"] = "fallback"
                audit["note"] = (
                    f"歌词正文与《{source_song.title}》最新 LRC 一致（{len(source_body)} 行），"
                    "并按原曲段落结构补回了段落标记"
                )
                return audit, rebuilt
        audit["note"] = (
            f"歌词正文与《{source_song.title}》最新 LRC 一致（{len(source_body)} 行），自审通过"
        )
        if not section_template:
            audit["note"] += "；原任务歌词没有段落标记，无法补回主歌/副歌结构，这版可能偏短"
        return audit, current_lyrics

    corrected = _rebuild_lyrics_with_source_body(current_lyrics, source_body)
    audit["body_matched"] = False
    audit["lyrics_corrected"] = True
    if submitted_has_sections:
        audit["sections_rebuilt"] = "llm"
    elif section_template:
        rebuilt = _rebuild_lyrics_from_template(section_template, source_body)
        if rebuilt:
            corrected = rebuilt
            audit["sections_rebuilt"] = "fallback"
    audit["issues"].append(
        f"传入歌词正文（{len(submitted_body)} 行）与《{source_song.title}》最新 LRC"
        f"（{len(source_body)} 行）不一致，已自动改用 LRC 中的最新歌词"
    )
    note = (
        f"检测到传入歌词与《{source_song.title}》最新 LRC 不一致，"
        f"已自动校正为最新 LRC 歌词（{len(source_body)} 行）后再生成"
    )
    if audit["sections_rebuilt"] == "llm":
        note += "，并保留了你传入的段落标记"
    elif audit["sections_rebuilt"] == "fallback":
        note += "，并按原曲段落结构补回了段落标记"
    else:
        note += "；原任务歌词没有段落标记，无法补回主歌/副歌结构，这版可能偏短"
    audit["note"] = note
    return audit, corrected


# ── 生成前一致性：本轮回复里展示的歌词/歌名必须与工具参数一致 ──────────────
_SECTION_LINE = re.compile(r"^\[([^\]]{1,30})\]$")
_ALLOWED_SECTIONS = {
    "intro",
    "verse",
    "prechorus",
    "chorus",
    "bridge",
    "outro",
    "buildup",
    "drop",
    "breakdown",
    "climax",
    "hook",
    "interlude",
    "instrumental",
    "rap",
    "refrain",
}
_PROSE_LINE = re.compile(
    r"^(?:已|请|如需|注意|参数|风格|时长|歌名|步骤|BPM)|"
    r"提案|按钮|尚未提交|点击|核对|调整|重新生成|包含完整|为你生成"
)
# 歌名后面可能跟 “｜76 BPM …” 这类元信息，遇到分隔符即截断，避免把风格当歌名
_REPLY_TITLE = re.compile(r"歌名\s*[:：]\s*《?([^》\n*｜|;；、]{1,60})")
_REPLY_TITLE_META = (
    "｜", "|", ";", "；", "、",
    "，风格", ", 风格", "，曲风", ", 曲风",
    "，BPM", ", BPM", "，时长", ", 时长",
)
_COMPARE_STRIP = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()《》\[\]【】…—\-]")


_REPLY_TITLE_NOTE = re.compile(
    r"新版|新版本|版本|自动编号|自动|保存为|保存|编号|原版|保持不变|重名"
)


def _reply_title_candidates(raw: str) -> list[str]:
    text = (raw or "").strip()
    for marker in _REPLY_TITLE_META:
        if marker in text:
            text = text.split(marker, 1)[0].strip()
    candidates = [text]
    # 「《夜行（新版会自动编号，原版保持不变）》」这类括号说明不是歌名的一部分。
    for opener in ("（", "("):
        if opener in text:
            head, tail = text.split(opener, 1)
            if head.strip() and _REPLY_TITLE_NOTE.search(tail):
                candidates.append(head.strip())
    return [item for item in candidates if item]


def _titles_match(left: str, right: str) -> bool:
    """歌名容错匹配：允许版本后缀/括号说明，但完全不同仍判失败。"""
    a, b = _compare_key(left), _compare_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    # 短标题不做包含匹配，避免“雨/雨夜”这类误放行
    return min(len(a), len(b)) >= 4 and (a in b or b in a)


def _compare_key(text: str) -> str:
    return _COMPARE_STRIP.sub("", text or "")


def _section_key(label: str) -> str:
    key = re.sub(r"[\s_-]+", "", (label or "").strip().lower())
    return re.sub(r"\d+$", "", key)


def _parse_lyric_sections(text: str, *, stop_at_prose: bool) -> list[tuple[str, list[str]]]:
    """按标准段落标记切分歌词；stop_at_prose 用于解析助手回复，遇到说明文字即停止当前段。"""
    sections: list[list[Any]] = []
    current: list[Any] | None = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        marker = _SECTION_LINE.fullmatch(line)
        if marker:
            key = _section_key(marker.group(1))
            if key in _ALLOWED_SECTIONS:
                current = [key, []]
                sections.append(current)
            else:
                current = None
            continue
        if current is None or not line:
            continue
        if stop_at_prose and (
            len(line) > 50
            or line.startswith(("**", "- ", "* ", "> ", "#"))
            or _PROSE_LINE.search(line)
        ):
            current = None
            continue
        normalized = _normalize_lyric_line(line)
        if normalized:
            current[1].append(normalized)
    return [(str(key), lines) for key, lines in sections if lines]


def _reply_consistency_issues(lyrics: str, title: str, reply: str) -> list[str]:
    """比对本轮回复中展示的歌名/歌词与工具参数，返回不一致项。"""
    issues: list[str] = []
    reply_titles = [
        candidate
        for item in _REPLY_TITLE.findall(reply or "")
        for candidate in _reply_title_candidates(item)
    ]
    if reply_titles and not any(_titles_match(title, item) for item in reply_titles):
        issues.append(f"回复歌名《{reply_titles[-1]}》与提案歌名《{title}》不一致")

    reply_sections = _parse_lyric_sections(reply, stop_at_prose=True)
    if not reply_sections:
        return issues
    tool_lines: dict[str, list[str]] = {}
    for key, lines in _parse_lyric_sections(lyrics, stop_at_prose=False):
        tool_lines.setdefault(key, []).extend(lines)
    for key, lines in reply_sections:
        if len(lines) < 2:
            continue
        candidates = tool_lines.get(key) or []
        if not candidates:
            issues.append(f"[{key}] 段落未出现在提案歌词中")
            break
        candidate_set = {_compare_key(line) for line in candidates}
        hits = sum(1 for line in lines if _compare_key(line) in candidate_set)
        if hits / len(lines) < 0.6:
            issues.append(f"[{key}] 段落的歌词与提案不一致")
            break
    return issues


def _assert_reply_consistency(lyrics: str, title: str, ctx: ToolContext) -> None:
    reply = getattr(ctx, "current_assistant_text", "") or ""
    if not reply.strip() or not (lyrics or "").strip():
        return
    issues = _reply_consistency_issues(lyrics, title, reply)
    if issues:
        raise ToolError(
            "生成前一致性检查未通过："
            + "；".join(issues[:2])
            + "。本轮回复中展示的歌词/歌名与工具参数不一致，可能复用了上一轮旧歌词；"
            "请重新写一版与回复一致的新歌词后再调用，不要沿用旧版。",
            code="reply_params_mismatch",
            retryable=True,
        )


def _proposal_request_id(ctx: ToolContext) -> str:
    """为一次生成提案派生稳定的幂等键。

    同一轮对话里可能出多个不同提案，因此把工具调用 ID 并入幂等键；
    没有工具调用 ID 时退回整轮对话的幂等键，保证至少同一轮重试不会重复扣费。
    """
    base = str(getattr(ctx, "generation_request_id", "") or "")
    call_id = re.sub(
        r"[^A-Za-z0-9._:-]", "-", str(getattr(ctx, "tool_call_id", "") or "")
    ).strip("-")
    if not call_id:
        return base
    return f"{base}-{call_id[:48]}"


def _local_generation_enabled(ctx: ToolContext) -> bool:
    """当前是否使用本地引擎；未知设置或测试替身按非本地处理。"""
    jobs = getattr(ctx, "jobs", None)
    settings = getattr(jobs, "settings", None)
    getter = getattr(settings, "generation_engine", None)
    if not callable(getter):
        return False
    try:
        return str(getter()).lower() == "local"
    except Exception:
        return False


def _assert_context_budget(
    ctx: ToolContext,
    *,
    style: str,
    lyrics: str,
    cot: str,
    duration_seconds: float,
) -> None:
    """本地引擎出提案前自审上下文预算；装不下时让助手压缩歌词后重试。"""
    if not _local_generation_enabled(ctx):
        return
    issue = context_budget_issue(
        style=style,
        lyrics=lyrics,
        cot=cot,
        duration_seconds=duration_seconds,
        max_seq_tokens=MAX_SEQ_TOKENS,
    )
    if issue:
        raise ToolError(issue, code="context_budget", retryable=True)


def _build_generation_payload(
    args: dict, ctx: ToolContext
) -> tuple[CreateGenerationJobRequest, dict]:
    """校验生成参数并跑歌词来源自审，返回 (已校验请求体, 自审报告)。

    本函数只准备数据，**不创建任何生成任务**，只在助手出「提案」（弹出按钮前）时调用。
    用户点击「开始生成」时不再重跑本逻辑，而是直接按已展示的参数登记任务。
    """
    if not isinstance(args.get("style"), str) or not args["style"].strip():
        raise ToolError("生成参数无效：style 必须是非空英文风格描述")
    payload = dict(args)
    seed = payload.get("seed", secrets.randbelow(2147483648))
    payload.setdefault("lyrics", "")
    payload.setdefault("cot", "full")
    payload.setdefault("steps", 32)
    payload.setdefault("cfg", 1.0)
    payload.setdefault("seed", seed)
    payload.setdefault("lm_seed", seed)
    payload.setdefault("abc", "")

    # 完整优先：生产固定 300 秒；测试模式允许用环境变量缩短时长上限。
    payload["duration_seconds"] = duration_cap()

    # 生成前自审：若用户要求沿用某首歌的歌词，强制核对其磁盘上最新 LRC，
    # 传入歌词过旧/未修改时自动改用最新 LRC 歌词。会从 payload 弹出 lyrics_from_song。
    audit, payload["lyrics"] = _audit_lyrics_payload(
        payload, ctx, str(payload.get("lyrics") or "")
    )

    # 参数完整性校验（模型无关守门）：
    # 非纯器乐必须有正文歌词；纯器乐只能有段落标记且 cot=full；
    # 用户明确要求的 BPM/人声/曲风必须落到 style；style 至少两个维度。
    issues, warnings = validate_generation_contract(
        lyrics=str(payload.get("lyrics") or ""),
        style=str(payload.get("style") or ""),
        cot=str(payload.get("cot") or ""),
        user_text=str(getattr(ctx, "user_text", "") or ""),
    )
    if issues:
        raise ToolError(
            "生成参数不合格：" + "；".join(issues) + "。请按提示修正后立即重试。",
            code="generation_contract",
            retryable=True,
        )
    if warnings:
        audit["warnings"] = warnings

    # 本地引擎上下文自审：歌词 + CoT 评分 + 生成预算放不下时，
    # 不展示生成按钮，先让助手自行压缩歌词并重新调用工具。
    _assert_context_budget(
        ctx,
        style=str(payload.get("style") or ""),
        lyrics=str(payload.get("lyrics") or ""),
        cot=str(payload.get("cot") or "full"),
        duration_seconds=float(payload.get("duration_seconds") or 0),
    )

    payload.setdefault("request_id", _proposal_request_id(ctx))
    try:
        body = CreateGenerationJobRequest.model_validate(payload)
    except ValidationError as exc:
        raise ToolError(
            _validation_message(exc), code="invalid_generation_params", retryable=True
        ) from exc
    # 模型可能在回复里写了新歌词，工具参数却复制了上一轮旧歌词；提交前强制对齐
    _assert_reply_consistency(body.lyrics, body.title, ctx)
    return body, audit


def _generate(args: dict, ctx: ToolContext) -> dict:
    # 无论用户有没有明确生成指令，都不做“提交”动作；参数齐全就直接出提案、展示按钮。
    # 按钮本身就是用户确认，未点击不会提交、不会扣费。
    # 按钮本身就是用户确认，未点击不会提交、不会扣费，因此这里不再用规则硬拦。
    body, audit = _build_generation_payload(args, ctx)
    lyrics_str = str(body.lyrics or "")
    body_lines = sum(
        1 for line in lyrics_str.splitlines() if line.strip() and not line.strip().startswith("[")
    )
    # request_id 必须随提案持久化：用户重复点击提交时由任务服务据此返回既有任务，
    # 避免同一提案登记出两个付费任务。
    params = body.model_dump()
    # 保留 lyrics_from_song 作为提案来源标记；点击提交时会剥离，不再重新自审。
    lyrics_from_song = args.get("lyrics_from_song")
    if lyrics_from_song is not None:
        params["lyrics_from_song"] = lyrics_from_song
    summary = {
        "title": body.title,
        "style": body.style,
        "lyrics_lines": body_lines,
        "duration_seconds": body.duration_seconds,
        "bpm": _guess_bpm_from_style(body.style),
        "seed": body.seed,
    }
    base_note = (
        "参数已就绪并通过自审，但尚未提交；请点击界面上的「开始生成」按钮确认后才会登记任务。"
        "如需调整歌名、风格或歌词，直接告诉我，我会更新提案。"
    )
    note = f"{audit['note']}；{base_note}" if audit.get("note") else base_note
    return {
        "ok": True,
        "state": "confirmation_required",
        "audit": audit,
        "proposal": {
            "type": "generate",
            "params": params,
            "summary": summary,
            "audit": audit,
        },
        "confirm_words": ["开始生成"],
        "note": note,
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
    local = str(getattr(job, "provider", "")) == "local"
    engine_label = "本地" if local else "云端"
    if job.status == "succeeded":
        return {"stage": "完成", "reason": "", "retryable": False, "next_actions": ["可以播放或下载成品"]}
    if job.status == "cancelled":
        return {"stage": "已取消", "reason": message, "retryable": True, "next_actions": ["如需成品可重新提交"]}
    if job.status in {"queued", "submitting", "running"}:
        stage = {
            "queued": "排队",
            "submitting": "提交",
            "running": f"{engine_label}生成",
        }[job.status]
        return {"stage": stage, "reason": message, "retryable": False, "next_actions": ["等待处理，不要重复提交"]}
    if job.status == "unknown":
        actions = (
            ["查看数据目录 logs/yue2-engine.log，确认本地引擎是否仍在运行"]
            if local
            else [
                "先到 RunningHub 控制台核对是否有对应任务",
                "确认云端没有在生成后再重新提交，避免重复扣费",
            ]
        )
        return {
            "stage": "提交",
            "reason": str(job.error or message or "提交结果未知"),
            "retryable": True,
            "next_actions": actions,
        }
    if local:
        if "模型" in message or "模型" in reason:
            return {
                "stage": "模型准备",
                "reason": reason,
                "retryable": True,
                "next_actions": [
                    "在「应用设置 → 音乐生成引擎」等待本地模型下载完成",
                    "下载失败时点击重试",
                ],
            }
        if "引擎" in message or "本地" in message:
            return {
                "stage": "本地引擎",
                "reason": reason,
                "retryable": True,
                "next_actions": [
                    "查看数据目录 logs/yue2-engine.log 中的引擎报错",
                    "确认显卡驱动支持 Vulkan，或在设置中切回云端引擎",
                ],
            }
    for marker, stage, actions in _FAILURE_HINTS:
        if marker in message:
            return {"stage": stage, "reason": reason, "retryable": True, "next_actions": actions}
    return {
        "stage": "未知",
        "reason": reason,
        "retryable": True,
        "next_actions": ["按错误信息处理后重新提交"],
    }


def _lyrics_status_label(status: str | None) -> str:
    return {
        "ready": "歌词已就绪",
        "missing": "没有歌词文件",
        "pending": "歌词对齐中",
        "running": "歌词对齐中",
        "failed": "歌词对齐失败",
    }.get(str(status or ""), "未知")


def _job_status_view(job, titles: dict[str, str], songs: dict | None = None) -> dict:
    view = _dump(job)
    view["song_title"] = titles.get(job.song_id, "")
    song = (songs or {}).get(job.song_id)
    lyrics_status = getattr(song, "lyrics_status", None)
    view["song_lyrics_status"] = lyrics_status
    view["lyrics_status_label"] = _lyrics_status_label(lyrics_status)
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
    songs = {song.id: song for song in _song_rows(ctx)}
    for job in jobs:
        ctx.emit({"type": "generation.updated", "job": _dump(job)})
    return {
        "ok": True,
        "jobs": [_job_status_view(job, titles, songs) for job in jobs],
        "note": (
            "先看 diagnosis.stage 说明失败环节，再按 next_actions 给出应对；"
            "按真实状态回答，不要补进度或承诺完成时间"
        ) if jobs else "当前没有生成任务",
    }


_CANCELLABLE_STATUSES = {"queued", "submitting", "running"}


def _cancellable_job_for_song(query: str, ctx: ToolContext):
    """按歌名/歌曲 ID 找到唯一的活动任务；有歧义或没有时抛错且不取消任何任务。"""
    songs = _song_rows(ctx)
    matches = [song for song in songs if song.id == query or song.title == query]
    if not matches:
        matches = [song for song in songs if query in song.title]
    if not matches:
        raise ToolError(f"没找到《{query}》，未取消任何任务")
    if len(matches) > 1:
        names = "、".join(f"《{song.title}》({song.id})" for song in matches[:5])
        raise ToolError(f"歌名匹配到多首，未取消任何任务；请改用歌曲 ID 指定：{names}")
    song = matches[0]
    candidates = [
        job
        for job in ctx.jobs.list()
        if job.song_id == song.id and job.status in _CANCELLABLE_STATUSES
    ]
    if not candidates:
        raise ToolError(f"《{song.title}》当前没有可取消的生成任务，未取消任何任务")
    if len(candidates) > 1:
        raise ToolError(
            f"《{song.title}》有多个可取消的任务，未取消任何任务；"
            "请改用歌曲 ID 或任务 ID 指定"
        )
    return candidates[0]


def _cancel(args: dict, ctx: ToolContext) -> dict:
    job_id = args.get("job_id")
    song_query = str(args.get("song") or "").strip()
    if job_id:
        selected = str(job_id)
    elif song_query:
        selected = _cancellable_job_for_song(song_query, ctx).id
    else:
        active = next(
            (
                job for job in ctx.jobs.list()
                if job.status in _CANCELLABLE_STATUSES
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
    title = _song_titles(ctx).get(job.song_id, "")
    note = f"已取消《{title}》的生成任务，结果以任务状态为准" if title else "取消结果以任务状态为准"
    return {"ok": True, "job": _dump(job), "song_title": title, "note": note}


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


def _build_regenerate_overrides(
    args: dict, ctx: ToolContext
) -> tuple[Song, dict[str, Any], dict]:
    """校验重做参数并跑歌词来源自审，返回 (源歌曲, overrides, 自审报告)。

    只准备数据、不登记任务，只在助手出「提案」（弹出按钮前）时调用；用户点击提交时
    直接按已展示的 overrides 登记，不再重跑本逻辑。
    """
    song = _find_song(args.get("song"), _song_rows(ctx))
    overrides: dict[str, Any] = {}
    if args.get("style") is not None:
        style = args["style"]
        if not isinstance(style, str) or not style.strip():
            raise ToolError("生成参数无效：style 必须是非空英文风格描述")
        overrides["style"] = style.strip()
    # 生成前自审：若本轮要求沿用某首歌的歌词，强制核对其磁盘上最新 LRC，
    # 传入歌词过旧/未修改时自动改用最新 LRC 歌词（会弹出 args 里的 lyrics_from_song）。
    current_lyrics = args["lyrics"] if isinstance(args.get("lyrics"), str) else ""
    audit, verified_lyrics = _audit_lyrics_payload(args, ctx, current_lyrics)
    if audit["checked"]:
        overrides["lyrics"] = verified_lyrics
    elif isinstance(args.get("lyrics"), str) and args["lyrics"].strip():
        # 空字符串代表模型没给新歌词，不能覆盖成空歌词；交给任务服务沿用原歌词
        overrides["lyrics"] = args["lyrics"]
    # 完整优先：生产固定 300 秒；测试模式允许缩短。
    overrides["duration_seconds"] = duration_cap()
    if isinstance(overrides.get("lyrics"), str):
        _assert_reply_consistency(overrides["lyrics"], song.title, ctx)
    return song, overrides, audit


def _guard_ambiguous_song_reference(ctx: ToolContext) -> None:
    """用户只给了歧义歌名时，禁止模型替用户选默认版本直接出提案。"""
    text = ctx.user_text or ""
    if re.search(r"歌曲\s*ID|第\s*\d+\s*首", text, re.I):
        return
    titles = re.findall(r"《([^》]{1,60})》", text)
    if len(titles) != 1:
        return
    try:
        _find_song(titles[0], _song_rows(ctx))
    except ToolError as exc:
        if "多首" in str(exc):
            raise ToolError(
                "用户给的歌名有歧义，必须先问清要重做哪一首，不能替用户选默认版本。"
                + str(exc)
            ) from exc


def _regenerate(args: dict, ctx: ToolContext) -> dict:
    # 无论用户有没有明确生成指令，都不做“提交”动作；参数齐全就直接出重做提案、展示按钮。
    # 按钮本身就是用户确认，未点击不会提交、不会扣费，因此这里不再用规则硬拦。
    _guard_ambiguous_song_reference(ctx)
    song, overrides, audit = _build_regenerate_overrides(args, ctx)
    # 没有显式覆盖歌词/风格时，重做会沿用源歌曲最近一次任务的歌词与风格；
    # 提案卡片必须展示这份真实沿用值，不能显示空风格或 0 行歌词。
    source_job = None
    try:
        candidates = [job for job in ctx.jobs.list() if job.song_id == song.id]
        if candidates:
            source_job = max(candidates, key=lambda job: job.created_at)
    except Exception:
        source_job = None
    source_style = (
        str(source_job.request.style or "")
        if source_job is not None
        else str(getattr(song, "style", "") or "")
    )
    source_lyrics = str(source_job.request.lyrics or "") if source_job is not None else ""
    lyrics_for_summary = (
        str(overrides.get("lyrics"))
        if "lyrics" in overrides
        else source_lyrics
    )
    lyrics_lines = sum(
        1 for line in lyrics_for_summary.splitlines()
        if line.strip() and not line.strip().startswith("[")
    )
    _assert_context_budget(
        ctx,
        style=source_style,
        lyrics=lyrics_for_summary,
        cot=str(source_job.request.cot) if source_job is not None else "full",
        duration_seconds=float(overrides.get("duration_seconds") or 0),
    )
    params = dict(overrides)
    # 保留 lyrics_from_song 作为提案来源标记；点击提交时会剥离，不再重新自审。
    lyrics_from_song = args.get("lyrics_from_song")
    if lyrics_from_song is not None:
        params["lyrics_from_song"] = lyrics_from_song
    params["song"] = song.id
    summary = {
        "title": song.title,
        "song_id": song.id,
        "style": overrides.get("style") or source_style,
        "lyrics_lines": lyrics_lines,
        "duration_seconds": overrides.get("duration_seconds"),
        "bpm": _guess_bpm_from_style(str(overrides.get("style") or source_style)),
    }
    base_note = (
        f"重做《{song.title}》的参数已就绪并通过自审，但尚未提交；"
        "请点击界面上的「开始生成」按钮确认后才会登记任务。"
        "新版本会作为独立歌曲出现在曲库，旧版本保持不变。"
    )
    note = f"{audit['note']}；{base_note}" if audit.get("note") else base_note
    return {
        "ok": True,
        "state": "confirmation_required",
        "audit": audit,
        "proposal": {
            "type": "regenerate",
            "song_id": song.id,
            "params": params,
            "summary": summary,
            "audit": audit,
        },
        "confirm_words": ["开始生成"],
        "note": note,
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


def _original_lyrics_text(ctx: ToolContext, song: Song) -> str:
    """读取生成时提交的原始歌词（lyrics.txt，回退 request.json），只有正文、无时间戳。"""
    if ctx.archive is None:
        raise ToolError("当前版本未启用本地曲库读取能力")
    if song.status != "ready":
        raise ToolError(f"《{song.title}》尚未生成完成，暂时无法读取原始歌词")
    target = ctx.archive.song_dir(song.id)
    lyrics_path = target / "lyrics.txt"
    try:
        if lyrics_path.is_file():
            return lyrics_path.read_text(encoding="utf-8")
        request_path = target / "request.json"
        if request_path.is_file():
            data = json.loads(request_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("lyrics"), str):
                return data["lyrics"]
    except (OSError, ValueError) as exc:
        raise ToolError(f"读取《{song.title}》原始歌词失败：{exc}") from exc
    raise ToolError(f"《{song.title}》没有原始歌词文件")


def _get_lrc(args: dict, ctx: ToolContext) -> dict:
    song = _find_song(args.get("song"), _song_rows(ctx))
    source = str(args.get("source") or "current").strip().lower()
    if source not in {"current", "original"}:
        raise ToolError("source 只能是 current 或 original")
    if source == "original":
        text = _original_lyrics_text(ctx, song)
        return {
            "ok": True,
            "song": _dump(song),
            "source": "original",
            "lyrics": text,
            "line_count": len([line for line in text.splitlines() if line.strip()]),
            "note": (
                "original 是生成时提交的原始歌词，只有正文、没有时间戳；"
                "手动改词、插入删除、重新对齐都不会改变它。"
                "如需改回原歌词，请按当前 LRC 的时间轴对齐后再用 update_song_lrc 写回。"
            ),
        }
    path = _lrc_file(ctx, song)
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError as exc:
        raise ToolError(f"读取《{song.title}》歌词失败：{exc}") from exc
    return {
        "ok": True,
        "song": _dump(song),
        "source": "current",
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
        # 与 API 编辑、对齐 worker 共用同一把歌词锁，避免互相覆盖
        with LYRICS_LOCK:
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
        return False, _apply_contract(
            name, {"ok": False, "error": f"未知工具：{name}"}, False
        )
    try:
        args = json.loads(arguments) if arguments.strip() else {}
    except ValueError:
        return False, _apply_contract(
            name, {"ok": False, "error": "工具参数不是合法 JSON，未执行任何操作"}, False
        )
    if not isinstance(args, dict):
        return False, _apply_contract(
            name, {"ok": False, "error": "工具参数必须是 JSON 对象，未执行任何操作"}, False
        )
    try:
        if name == "generate_music":
            result = _generate(args, ctx)
        elif name == "regenerate_song":
            result = _regenerate(args, ctx)
        elif name == "get_status":
            result = _get_status(args, ctx)
        elif name == "cancel_generation":
            result = _cancel(args, ctx)
        elif name == "play_song":
            result = _play(args, ctx)
        elif name == "stop_playback":
            result = _stop(ctx)
        elif name == "retry_lyrics_alignment":
            result = _retry_alignment(args, ctx)
        elif name == "get_song_lrc":
            result = _get_lrc(args, ctx)
        elif name == "update_song_lrc":
            result = _update_lrc(args, ctx)
        else:
            result = _song_info(args, ctx)
        return True, _apply_contract(name, result, True)
    except ToolError as exc:
        return False, _apply_contract(
            name,
            {
                "ok": False,
                "error": str(exc),
                "code": getattr(exc, "code", "tool_error"),
                "retryable": bool(getattr(exc, "retryable", False)),
            },
            False,
        )
    except Exception as exc:
        return False, _apply_contract(
            name, {"ok": False, "error": f"工具执行失败：{getattr(exc, 'detail', exc)}"}, False
        )
