from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.job_service import GenerationJobService, JobConflictError, JobNotFoundError
from app.library import SongLibrary
from app.models import CreateGenerationJobRequest, GenerationJob, Song
from app.runninghub_client import RunningHubError


class ToolError(RuntimeError):
    pass


_GENERATION_PROPERTIES = {
    "title": {"type": "string", "description": "简短歌名"},
    "style": {
        "type": "string",
        "description": "英文风格标签：曲风、配器、人声、语言、情绪、BPM 与制作质感",
    },
    "lyrics": {
        "type": "string",
        "description": "完整中文歌词，分行并带 [Verse]/[Chorus] 等段落标记；纯器乐留空",
    },
    "duration_seconds": {
        "type": "number",
        "minimum": 15,
        "maximum": 300,
        "description": "RunningHub 最大时长（秒），不是实际成品时长承诺",
    },
    "cot": {"type": "string", "enum": ["full", "melody", "off"]},
    "steps": {"type": "integer", "minimum": 4, "maximum": 64},
    "cfg": {"type": "number", "minimum": 1.0, "maximum": 5.0},
    "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
    "abc": {"type": "string", "description": "可选 ABC 乐谱；通常留空由云端规划"},
    "lm_seed": {"type": ["integer", "null"], "minimum": 0, "maximum": 2147483647},
}

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "generate_music",
            "description": (
                "真正登记一次 RunningHub API 音乐生成任务。用户明确说生成、开始、来一版，"
                "或直接说想要一首歌、帮我写/创作一首歌、随便来一首时调用，不必再次确认；"
                "讨论方案、询问方法或否定生成时禁止调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": _GENERATION_PROPERTIES,
                "required": ["title", "style"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_status",
            "description": "读取真实生成任务状态；回答进度、失败原因前必须先调用。",
            "parameters": {
                "type": "object",
                "properties": {"job_id": {"type": "string", "description": "可选任务 ID"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_generation",
            "description": "取消指定或当前正在排队的 RunningHub 任务，结果以真实任务状态为准。",
            "parameters": {
                "type": "object",
                "properties": {"job_id": {"type": "string", "description": "可选任务 ID"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "play_song",
            "description": "发送播放事件；song 可为歌名、歌曲 ID 或第 N 首，留空播放最新可播放歌曲。",
            "parameters": {
                "type": "object",
                "properties": {"song": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stop_playback",
            "description": "发送停止播放事件。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_song_info",
            "description": "读取曲库真实歌名、状态、时长与歌词状态，不得猜测。",
            "parameters": {
                "type": "object",
                "properties": {"song": {"type": "string", "description": "留空则返回曲库摘要"}},
                "additionalProperties": False,
            },
        },
    },
]

TOOL_NAMES = {item["function"]["name"] for item in TOOL_SCHEMAS}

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
    r"(?:开始生成|直接生成|立即生成|马上生成|生成一首|生成一版|生成这首|"
    r"来一版|来一首|出一版|跑一版|开始出歌|提交生成|就这样出|开始吧|"
    r"(?:帮我|给我|为我|替我)(?:(?:写|创作|做)(?:一首|首歌|一版)|一首|首歌)|"
    r"(?:写|创作|做)(?:一首|首歌|一版)|"
    r"我(?:只是|只|就|现在)?(?:想要|要)(?:一首|首歌|一版)|"
    r"^开始$|^生成$|^开始[，。！？!?,；;]|^生成[，。！？!?,；;])"
)


def has_explicit_generation_intent(text: str) -> bool:
    normalized = " ".join(text.strip().lower().split())
    if not normalized or normalized.endswith(("吗？", "吗?", "吗")):
        return False
    if _NEGATIVE.search(normalized) or _DISCUSSION.search(normalized):
        return False
    return bool(_POSITIVE.search(normalized))


@dataclass
class ToolContext:
    jobs: GenerationJobService
    library: SongLibrary
    explicit_generation: bool
    generation_request_id: str
    emit: Callable[[dict], None]
    generation_job: GenerationJob | None = None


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


def _generate(args: dict, ctx: ToolContext) -> dict:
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


def _get_status(args: dict, ctx: ToolContext) -> dict:
    job_id = args.get("job_id")
    if job_id:
        try:
            jobs = [ctx.jobs.get(str(job_id))]
        except JobNotFoundError as exc:
            raise ToolError("生成任务不存在") from exc
    else:
        jobs = ctx.jobs.list()[:10]
    for job in jobs:
        ctx.emit({"type": "generation.updated", "job": _dump(job)})
    return {
        "ok": True,
        "jobs": [_dump(job) for job in jobs],
        "note": "按返回的真实状态回答，不要补进度或承诺完成时间" if jobs else "当前没有生成任务",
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


def _song_info(args: dict, ctx: ToolContext) -> dict:
    songs = _song_rows(ctx)
    if not songs:
        return {"ok": True, "count": 0, "songs": [], "note": "曲库为空"}
    if not str(args.get("song") or "").strip():
        return {
            "ok": True,
            "count": len(songs),
            "songs": [_dump(song) for song in songs[:20]],
            "note": "第 1 首是最新的，只回答用户问到的真实字段",
        }
    song = _find_song(args.get("song"), songs)
    return {"ok": True, "song": _dump(song), "note": "只按真实字段回答"}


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
        if name == "get_status":
            return True, _get_status(args, ctx)
        if name == "cancel_generation":
            return True, _cancel(args, ctx)
        if name == "play_song":
            return True, _play(args, ctx)
        if name == "stop_playback":
            return True, _stop(ctx)
        return True, _song_info(args, ctx)
    except ToolError as exc:
        return False, {"ok": False, "error": str(exc)}
    except Exception as exc:
        return False, {"ok": False, "error": f"工具执行失败：{getattr(exc, 'detail', exc)}"}
