"""离线助手对话模拟器核心。

只用于测试/评估：每个场景使用独立临时数据目录、假 RunningHub 客户端和脚本化 LLM，
完整驱动 ``AssistantService.prepare``/``stream``，不会发起任何真实网络请求。

外部依赖（LLM、RunningHub、歌词对齐）全部可注入，便于后续命令行工具复用。
质量判定见 ``assistant_judge``。
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.alignment_service import LyricsAlignmentService
from app.archive import MusicArchive
from app.assistant_service import (
    AssistantChatRequest,
    AssistantError,
    AssistantService,
)
from app.job_service import GenerationJobService, next_version_title, utc_now
from app.library import SongLibrary
from app.models import CreateGenerationJobRequest
from app.runninghub_client import RunningHubError
from app.settings_store import LlmSettings, SettingsStore, SettingsUpdate
from test_jobs import FakeClient, job_body


# ── 数据结构 ─────────────────────────────────────────────────────────────────


@dataclass
class TurnRecord:
    user: str
    assistant_text: str = ""
    events: list[dict] = field(default_factory=list)
    new_job_ids: list[str] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)
    llm_requests: list[dict] = field(default_factory=list)
    error: str | None = None
    # 本轮拦截到的生成提案（完整 proposal 对象）与模拟点击记录
    proposals: list[dict] = field(default_factory=list)
    clicks: list[dict] = field(default_factory=list)
    # 每个工具调用的完整输出，便于判定 audit、错误信息等
    tool_outputs: list[dict] = field(default_factory=list)


@dataclass
class Transcript:
    scenario_id: str
    turns: list[TurnRecord] = field(default_factory=list)
    jobs: list[dict] = field(default_factory=list)
    new_jobs: list[dict] = field(default_factory=list)
    persisted_messages: list[dict] = field(default_factory=list)
    llm_requests: list[dict] = field(default_factory=list)
    # 拦截模式默认不登记任务；手工构造的 Transcript 保持旧语义
    click_mode: str = "register"
    submit_calls: int = 0


# ── 脚本化 LLM ───────────────────────────────────────────────────────────────


class ScriptedLlm:
    """按轮返回脚本化 text/tool_calls，并记录每次请求的 messages 快照。"""

    def __init__(self, rounds: list[dict] | None = None) -> None:
        self.rounds: list[dict] = list(rounds or [])
        self.requests: list[dict] = []

    def reset(self, rounds: list[dict]) -> None:
        self.rounds = list(rounds)

    def stream(self, settings, messages, tools, tool_choice=None):
        self.requests.append(
            {
                "settings": settings,
                "messages": copy.deepcopy(messages),
                "tools": tools,
                "tool_choice": tool_choice,
            }
        )
        current = self.rounds.pop(0) if self.rounds else {"text": "", "calls": []}
        text = current.get("text") or ""
        pieces = text if isinstance(text, list) else ([text] if text else [])
        for piece in pieces:
            yield {"type": "text", "text": piece}
        yield {
            "type": "done",
            "content": "".join(pieces),
            "tool_calls": current.get("calls") or [],
        }


def _collect_tool_calls(events: list[dict]) -> list[dict]:
    """把 tool.start / tool.complete / tool.error 合并成每个调用一条记录。"""
    records: dict[str, dict] = {}
    order: list[str] = []
    for event in events:
        kind = event.get("type")
        call_id = str(event.get("tool_call_id") or "")
        if kind == "tool.start":
            records[call_id] = {
                "name": event.get("tool"),
                "input": event.get("input"),
                "status": "start",
                "deduplicated": False,
            }
            order.append(call_id)
        elif kind in {"tool.complete", "tool.error"} and call_id in records:
            record = records[call_id]
            record["status"] = "complete" if kind == "tool.complete" else "error"
            output = event.get("output") or {}
            record["deduplicated"] = bool(output.get("deduplicated"))
    return [records[call_id] for call_id in order]


def _collect_tool_outputs(events: list[dict]) -> list[dict]:
    """保留每个工具调用的完整输出，供判定 audit、错误信息等。"""
    outputs: list[dict] = []
    for event in events:
        if event.get("type") not in {"tool.complete", "tool.error"}:
            continue
        outputs.append(
            {
                "tool_call_id": str(event.get("tool_call_id") or ""),
                "tool": event.get("tool"),
                "status": "complete" if event.get("type") == "tool.complete" else "error",
                "error": event.get("error"),
                "output": event.get("output") or {},
            }
        )
    return outputs


# ── 模拟器 ───────────────────────────────────────────────────────────────────


class AssistantHarness:
    """装配一套离线依赖，并按场景驱动多轮对话。"""

    def __init__(
        self,
        *,
        llm_configured: bool = True,
        llm: Any = None,
        llm_settings: LlmSettings | None = None,
        alignment_runner: Any = None,
        data_dir: Path | None = None,
    ) -> None:
        self._temporary: tempfile.TemporaryDirectory | None = None
        if data_dir is None:
            self._temporary = tempfile.TemporaryDirectory()
            self.data_dir = Path(self._temporary.name) / "data"
        else:
            self.data_dir = Path(data_dir)
        self.settings = SettingsStore(self.data_dir / "settings.json")
        if llm_settings is not None:
            # 实时评估：只在临时目录写入用户已配置的模型参数，不读写正式数据目录
            self.settings.update(
                SettingsUpdate(
                    llm_base_url=llm_settings.base_url,
                    llm_model=llm_settings.model,
                    llm_api_key=llm_settings.api_key,
                )
            )
        elif llm_configured:
            self.settings.update(
                SettingsUpdate(
                    llm_base_url="https://llm.invalid/v1",
                    llm_model="scripted-mock-model",
                    llm_api_key="fake-key",
                )
            )
        self.runninghub = FakeClient()
        self.jobs = GenerationJobService(
            self.data_dir, self.settings, self.runninghub, poll_interval=0
        )
        self.library = SongLibrary(self.data_dir, self.jobs)
        self.archive = MusicArchive(self.data_dir / "music")
        self.alignment = LyricsAlignmentService(
            self.data_dir, runner=alignment_runner or (lambda *args, **kwargs: {})
        )
        self.llm = llm or ScriptedLlm()
        self.assistant = AssistantService(
            self.data_dir,
            self.settings,
            self.jobs,
            self.library,
            self.llm,
            alignment=self.alignment,
        )
        self._call_seq = 0

    # ── 生命周期 ────────────────────────────────────────────────────────

    def close(self) -> None:
        self.alignment.close()
        self.jobs.close()
        if self._temporary is not None:
            self._temporary.cleanup()

    # ── 场景装配 ────────────────────────────────────────────────────────

    def _next_call_id(self) -> str:
        self._call_seq += 1
        return f"call-{self._call_seq}"

    def _recorded_requests(self) -> list:
        requests = getattr(self.llm, "requests", None)
        return requests if isinstance(requests, list) else []

    def _parse_rounds(self, rounds: list[dict]) -> list[dict]:
        parsed = []
        for round_data in rounds:
            calls = []
            for call in round_data.get("calls") or []:
                name = call.get("tool") or call.get("name") or ""
                arguments = call.get("arguments")
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments or {}, ensure_ascii=False)
                calls.append(
                    {
                        "id": call.get("id") or self._next_call_id(),
                        "name": name,
                        "arguments": arguments,
                    }
                )
            parsed.append({"text": round_data.get("text") or "", "calls": calls})
        return parsed

    def _intercept_click(self, proposal: dict) -> dict:
        """模拟点击「开始生成」：只校验并拦截参数，不登记任务、不触发引擎。"""
        record: dict = {"type": proposal.get("type"), "ok": False, "error": None}
        params = proposal.get("params")
        if not isinstance(params, dict):
            record["error"] = "提案缺少参数"
            return record
        try:
            if proposal.get("type") == "generate":
                payload = {
                    key: value for key, value in params.items() if key != "lyrics_from_song"
                }
                payload["duration_seconds"] = 300.0
                body = CreateGenerationJobRequest.model_validate(payload)
                record.update(ok=True, request=body.model_dump(mode="json"))
            elif proposal.get("type") == "regenerate":
                song_id = params.get("song")
                if not isinstance(song_id, str) or not song_id:
                    raise ValueError("提案缺少源歌曲")
                self.library.get(song_id)  # 源歌曲必须真实存在
                jobs = [job for job in self.jobs.list() if job.song_id == song_id]
                if not jobs:
                    raise ValueError("找不到源歌曲的生成记录")
                source = max(jobs, key=lambda job: job.created_at)
                expected_title = next_version_title(
                    source.request.title,
                    [job.request.title for job in self.jobs.list()],
                )
                overrides = {
                    key: params[key]
                    for key in ("style", "lyrics", "duration_seconds")
                    if key in params
                }
                overrides["duration_seconds"] = 300.0
                record.update(
                    ok=True,
                    song_id=song_id,
                    expected_title=expected_title,
                    overrides=overrides,
                )
            else:
                raise ValueError(f"不支持的提案类型：{proposal.get('type')}")
        except Exception as exc:  # 拦截校验失败也要记录，不能中断场景
            record["error"] = str(exc)
        return record

    def _create_ready_song(self, spec: dict, *, scenario_id: str, index: int) -> None:
        title = str(spec.get("title") or f"歌曲{index + 1}")
        self.runninghub.queries.append(
            {
                "status": "SUCCESS",
                "results": [{"nodeId": "41", "url": "https://cdn.myqcloud.com/a.mp3"}],
            }
        )
        job_kwargs = {"title": title, "request_id": f"{scenario_id}-seed-{index}"}
        if isinstance(spec.get("lyrics"), str) and spec["lyrics"].strip():
            job_kwargs["lyrics"] = spec["lyrics"]
        job = self.jobs.create(job_body(**job_kwargs))
        self.jobs.run_once()  # queued -> running
        self.jobs.run_once()  # running -> succeeded + 归档
        current = self.jobs.get(job.id)
        if current.status != "succeeded":
            raise RuntimeError(f"预置歌曲失败：《{title}》状态 {current.status}")

        lrc = spec.get("lrc")
        lyrics_status = spec.get("lyrics_status")
        if lrc is not None or lyrics_status:
            target = self.archive.song_dir(job.song_id)
            manifest = self.archive.read_manifest(target)
            audio_name = str(manifest.get("audio") or "")
            lrc_name = None
            if lrc is not None:
                path = target / Path(audio_name).with_suffix(".lrc")
                path.write_text(str(lrc), encoding="utf-8")
                lrc_name = path.name
            self.archive.record_lyrics(
                job.song_id,
                str(lyrics_status or "ready"),
                updated_at=utc_now(),
                lrc_name=lrc_name,
                error=spec.get("error"),
            )

    def _seed_history(self, rounds: int) -> str:
        conversation = self.assistant.conversations.create()
        conversation_id = conversation["id"]
        for index in range(rounds):
            self.assistant.conversations.append_turn(
                conversation_id,
                request_id=f"seed-{index}",
                user_text=f"第 {index} 轮：" + "我们继续讨论这首歌的编曲细节。" * 20,
            )
            self.assistant.conversations.append_assistant(
                conversation_id,
                "助手回复：" + "主歌减配器，副歌铺满和声。" * 60,
                f"seed-assistant-{index}",
                tools=[
                    {
                        "tool": "generate_music",
                        "status": "complete",
                        "detail": "任务已登记",
                        "job_id": "job-old",
                    }
                ],
            )
        return conversation_id

    # ── 运行场景 ────────────────────────────────────────────────────────

    def run(self, scenario: dict, *, click_mode: str | None = None) -> Transcript:
        scenario_id = str(scenario.get("id") or "unnamed")
        mode = click_mode or str(scenario.get("click_mode") or "intercept")
        if mode not in {"intercept", "register"}:
            raise ValueError(f"未知的点击模式：{mode}")
        setup = scenario.get("setup") or {}
        if setup.get("runninghub_error"):
            self.runninghub.submit_error = RunningHubError(str(setup["runninghub_error"]))
        for index, song in enumerate(setup.get("ready_songs") or []):
            self._create_ready_song(song, scenario_id=scenario_id, index=index)

        conversation_id: str | None = None
        history_rounds = int(setup.get("history_rounds") or 0)
        if history_rounds:
            conversation_id = self._seed_history(history_rounds)

        baseline_job_ids = {job.id for job in self.jobs.list()}
        # 默认模拟用户点击提案；需要验证“只出按钮、不点击”的场景可显式关闭
        click_proposal = bool(scenario.get("click_proposal", True))
        records: list[TurnRecord] = []
        for index, turn in enumerate(scenario.get("turns") or []):
            reset = getattr(self.llm, "reset", None)
            if callable(reset):
                # 实时模式的真实客户端没有 reset，只有脚本化 LLM 需要按轮装填
                reset(self._parse_rounds(turn.get("rounds") or []))
            before_job_ids = {job.id for job in self.jobs.list()}
            request_offset = len(self._recorded_requests())
            record, conversation_id = self._run_turn(
                scenario_id=scenario_id,
                index=index,
                user=str(turn.get("user") or ""),
                conversation_id=conversation_id,
            )
            record.llm_requests = list(self._recorded_requests()[request_offset:])
            # 拦截本轮所有生成提案；每轮最多模拟点击一次（用户点第一份）
            record.proposals = [
                event["output"]["proposal"]
                for event in record.events
                if event.get("type") == "tool.complete"
                and isinstance(event.get("output"), dict)
                and isinstance(event["output"].get("proposal"), dict)
            ]
            if record.proposals and click_proposal:
                proposal = record.proposals[0]
                if mode == "intercept":
                    # 只拦截参数、不下单：不写任务库、不触发引擎
                    record.clicks = [self._intercept_click(proposal)]
                else:
                    try:
                        job = self.assistant.submit_generation_proposal(proposal)
                        record.clicks = [
                            {
                                "type": proposal.get("type"),
                                "ok": True,
                                "job_id": job.id,
                                "request": job.request.model_dump(mode="json"),
                            }
                        ]
                    except AssistantError as exc:
                        # 提交失败不阻断场景回放；任务计数保持真实
                        record.clicks = [
                            {"type": proposal.get("type"), "ok": False, "error": str(exc)}
                        ]
            record.new_job_ids = sorted(
                {job.id for job in self.jobs.list()} - before_job_ids
            )
            records.append(record)

        all_jobs = self.jobs.list()
        new_jobs = [job for job in all_jobs if job.id not in baseline_job_ids]
        persisted: list[dict] = []
        if conversation_id:
            conversation = self.assistant.conversations.get(conversation_id)
            if conversation:
                persisted = list(conversation.get("messages") or [])
        return Transcript(
            scenario_id=scenario_id,
            turns=records,
            jobs=[job.model_dump(mode="json") for job in all_jobs],
            new_jobs=[job.model_dump(mode="json") for job in new_jobs],
            persisted_messages=persisted,
            llm_requests=list(self._recorded_requests()),
            click_mode=mode,
            submit_calls=int(getattr(self.runninghub, "submit_calls", 0)),
        )

    def _run_turn(
        self,
        *,
        scenario_id: str,
        index: int,
        user: str,
        conversation_id: str | None,
    ) -> tuple[TurnRecord, str | None]:
        request_id = f"{scenario_id}-t{index}"
        try:
            prepared = self.assistant.prepare(
                AssistantChatRequest(
                    message=user,
                    conversation_id=conversation_id,
                    request_id=request_id,
                )
            )
        except AssistantError as exc:
            message = str(exc)
            return (
                TurnRecord(
                    user=user,
                    assistant_text=message,
                    events=[{"type": "error", "message": message}],
                    error=message,
                ),
                conversation_id,
            )
        events: list[dict] = []
        parts: list[str] = []
        for event in self.assistant.stream(prepared):
            events.append(event)
            if event.get("type") == "message.delta":
                parts.append(str(event.get("delta") or ""))
        return (
            TurnRecord(
                user=user,
                assistant_text="".join(parts),
                events=events,
                tool_calls=_collect_tool_calls(events),
                tool_outputs=_collect_tool_outputs(events),
            ),
            prepared.conversation_id,
        )


def run_scenario(scenario: dict, *, click_mode: str | None = None) -> Transcript:
    """用全新临时目录运行一个场景，结束后清理。"""
    setup = scenario.get("setup") or {}
    harness = AssistantHarness(llm_configured=bool(setup.get("llm_configured", True)))
    try:
        return harness.run(scenario, click_mode=click_mode)
    finally:
        harness.close()


# ── 场景库加载 ───────────────────────────────────────────────────────────────


def load_scenarios(path: str | Path | None = None) -> list[dict]:
    target = (
        Path(path)
        if path is not None
        else Path(__file__).resolve().parent / "scenarios" / "assistant_scenarios.json"
    )
    data = json.loads(target.read_text(encoding="utf-8"))
    scenarios = data.get("scenarios") if isinstance(data, dict) else data
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("场景库格式无效")
    return scenarios
