import io
import json
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.alignment_service import LyricsAlignmentService
from app.archive import MusicArchive
from app.assistant_llm import OpenAICompatibleClient
from app.assistant_service import (
    HISTORY_SUMMARY_CHARS,
    MAX_FOLLOW_UP_CHARS,
    MAX_FOLLOW_UPS,
    MAX_HISTORY_CHARS,
    AssistantService,
    _parse_follow_ups,
)
from app.assistant_tools import (
    TOOL_NAMES,
    ToolError,
    _audit_lyrics_payload,
    _body_lines_of,
    _detect_source_song_query,
    _generate,
    _rebuild_lyrics_with_source_body,
    _reply_consistency_issues,
    has_explicit_generation_intent,
    is_lyrics_only_request,
)
from app.job_service import GenerationJobService
from app.library import SongLibrary
from app.main import create_app
from app.models import CreateGenerationJobRequest
from app.runninghub_client import RunningHubError
from app.settings_store import LlmSettings, SettingsStore, SettingsUpdate
from test_jobs import FakeClient, job_body


def generation_call(call_id="call-generate", **changes):
    arguments = {
        "title": "夜路",
        "style": "dream pop, warm electric piano, soft female vocal, Mandarin, 84 bpm",
        "lyrics": "[Verse]\n路灯陪着晚归的人\n\n[Chorus]\n别关掉回家的灯",
        "duration_seconds": 180,
        "cot": "full",
        "steps": 32,
        "cfg": 1.0,
        "seed": 42,
        "abc": "",
        "lm_seed": 42,
    }
    arguments.update(changes)
    return {
        "id": call_id,
        "name": "generate_music",
        "arguments": json.dumps(arguments, ensure_ascii=False),
    }


def tool_call(name, arguments=None, call_id="call-tool"):
    return {
        "id": call_id,
        "name": name,
        "arguments": json.dumps(arguments or {}, ensure_ascii=False),
    }


def _body_lines(lyrics):
    return [
        line.strip()
        for line in (lyrics or "").splitlines()
        if line.strip() and not line.strip().startswith("[")
    ]


class _SseResponse:
    def __init__(self, lines: list[bytes]) -> None:
        self.headers = Message()
        self.headers["Content-Type"] = "text/event-stream"
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        return iter(self._lines)


class LlmPayloadTests(unittest.TestCase):
    def test_runninghub_llm_disables_reasoning(self):
        opened: dict = {}

        class Opener:
            def open(self, request, timeout):
                opened["payload"] = json.loads(request.data)
                return _SseResponse([b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', b"data: [DONE]\n\n"])

        client = OpenAICompatibleClient(opener=Opener())
        settings = LlmSettings(
            base_url="https://llm.runninghub.cn/v1",
            model="deepseek/deepseek-v4.1-flash",
            api_key="test-key",
        )
        list(client.stream(settings, [{"role": "user", "content": "Hi"}], []))
        self.assertEqual(opened["payload"]["reasoning_effort"], "none")
        self.assertEqual(opened["payload"]["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(opened["payload"]["stream_options"], {"include_usage": True})
        self.assertEqual(opened["payload"]["max_tokens"], 1600)


class FakeLlm:
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.requests = []

    def stream(self, settings, messages, tools, tool_choice=None):
        self.requests.append(
            {
                "settings": settings,
                "messages": messages,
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
            "usage": current.get("usage"),
        }


def sse_events(response):
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]


class AssistantApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.settings.update(
            SettingsUpdate(
                llm_base_url="https://llm.invalid/v1",
                llm_model="mock-music-model",
                llm_api_key="mock-key",
            )
        )
        self.runninghub = FakeClient()
        self.jobs = GenerationJobService(
            self.data_dir,
            self.settings,
            self.runninghub,
            poll_interval=0,
        )
        self.library = SongLibrary(self.data_dir, self.jobs)
        self.archive = MusicArchive(self.data_dir / "music")
        self.alignment = LyricsAlignmentService(self.data_dir, runner=lambda *args, **kwargs: {})
        self.llm = FakeLlm([])
        self.assistant = AssistantService(
            self.data_dir,
            self.settings,
            self.jobs,
            self.library,
            self.llm,
            alignment=self.alignment,
        )
        self.client = TestClient(
            create_app(
                self.settings,
                data_dir=self.data_dir,
                job_service=self.jobs,
                assistant_service=self.assistant,
            )
        )

    def tearDown(self):
        self.client.close()
        self.alignment.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    def chat(self, message, request_id="turn-1", conversation_id=None):
        response = self.client.post(
            "/api/assistant/chat",
            json={
                "message": message,
                "request_id": request_id,
                "conversation_id": conversation_id,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response, sse_events(response)

    def test_chat_records_llm_usage(self):
        self.llm.rounds = [
            {
                "text": "你好",
                "calls": [],
                "usage": {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35},
            }
        ]
        self.chat("你好")
        stats = self.assistant.usage_store.stats("all")
        self.assertEqual(stats["llm"]["calls"], 1)
        self.assertEqual(stats["llm"]["calls_with_usage"], 1)
        self.assertEqual(stats["llm"]["prompt_tokens"], 30)
        self.assertEqual(stats["llm"]["completion_tokens"], 5)
        self.assertEqual(stats["llm"]["total_tokens"], 35)

    def test_local_context_overflow_makes_assistant_shorten_lyrics_before_proposal(self):
        self.settings.update(SettingsUpdate(generation_engine="local"))
        long_lyrics = "[Verse]\n" + "\n".join(
            "这是一行很长的中文歌词用来占满上下文预算" for _ in range(320)
        )
        short_lyrics = "[Verse]\n风吹过旧街\n灯还亮着\n[Chorus]\n别回头\n继续走"
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "上下文自审",
                            "style": "Chinese pop, female vocal, 90 BPM, warm piano",
                            "lyrics": long_lyrics,
                            "cot": "full",
                        },
                        "call-context-long",
                    )
                ],
            },
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "上下文自审",
                            "style": "Chinese pop, female vocal, 90 BPM, warm piano",
                            "lyrics": short_lyrics,
                            "cot": "full",
                        },
                        "call-context-short",
                    )
                ],
            },
        ]

        _, events = self.chat("开始生成一首中文流行歌")

        errors = [event for event in events if event["type"] == "tool.error"]
        self.assertEqual(errors, [])
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["params"]["lyrics"], short_lyrics)
        self.assertEqual(self.jobs.list(), [])

    def test_context_self_review_error_surfaces_after_retry_still_too_long(self):
        self.settings.update(SettingsUpdate(generation_engine="local"))
        long_lyrics = "[Verse]\n" + "\n".join(
            "这是一行很长的中文歌词用来占满上下文预算" for _ in range(320)
        )
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "上下文自审失败",
                            "style": "Chinese pop, female vocal, 90 BPM, warm piano",
                            "lyrics": long_lyrics,
                            "cot": "full",
                        },
                        f"call-context-{index}",
                    )
                ],
            }
            for index in range(2)
        ]

        _, events = self.chat("开始生成一首中文流行歌")

        errors = [event for event in events if event["type"] == "tool.error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("压缩", errors[0]["error"])
        self.assertEqual(self._proposals(events), [])
        self.assertEqual(self.jobs.list(), [])

    @staticmethod
    def _proposals(events):
        """收集一轮对话里所有 tool.complete 携带的生成提案（去重前的原始提案）。"""
        return [
            event["output"]["proposal"]
            for event in events
            if event["type"] == "tool.complete"
            and isinstance(event.get("output"), dict)
            and event["output"].get("proposal")
        ]

    def _submit_proposal(self, proposal):
        """模拟用户点击「开始生成」按钮：调用提交端点真正登记任务。"""
        response = self.client.post("/api/assistant/generate", json={"proposal": proposal})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_discussion_call_only_shows_proposal_without_submitting(self):
        folk_style = "Chinese folk, warm acoustic guitar, soft female vocal, Mandarin, 84 bpm"
        self.llm.rounds = [
            {
                "text": "可以先把副歌写得更克制。",
                "calls": [
                    generation_call(style=folk_style),
                    generation_call("duplicate-call", style=folk_style),
                ],
            },
            {"text": "参数已就绪，请点击「开始生成」。", "calls": []},
        ]
        response, events = self.chat("讨论一下如何生成民谣，先不要开始")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self.assertTrue(self._proposals(events))
        self.assertEqual(len(self.llm.requests), 2)
        self.assertEqual(events[-1]["type"], "message.complete")

        conversation_id = response.headers["x-conversation-id"]
        stored = self.client.get(f"/api/assistant/conversations/{conversation_id}").json()
        self.assertEqual([message["role"] for message in stored["messages"]], ["user", "assistant"])
        self.assertIn("参数已就绪，请点击「开始生成」", stored["messages"][-1]["content"])
        self.assertEqual(self.client.get("/api/assistant/conversations").json()["conversations"][0]["id"], conversation_id)

    def test_lyrics_draft_request_does_not_submit(self):
        self.llm.rounds = [
            {"text": "[Verse]\n路灯陪着晚归的人\n\n[Chorus]\n别关掉回家的灯", "calls": []},
        ]
        _, events = self.chat("先给我写段歌词", request_id="lyrics-draft")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self.assertEqual(events[-1]["type"], "message.complete")
        system_notes = [
            message["content"]
            for message in self.llm.requests[0]["messages"]
            if message["role"] == "system"
        ]
        self.assertTrue(any("只要求歌词草稿" in note for note in system_notes))

    def test_resubmission_command_submits_again(self):
        self.llm.rounds = [
            {"text": "沿用上一版参数重新提交。", "calls": [generation_call("call-resubmit", title="星痕")]},
            {"text": "任务已登记，等待云端处理。", "calls": []},
        ]
        _, events = self.chat("把星痕再次提交一次", request_id="resubmit-once")
        self.assertEqual(len(self.jobs.list()), 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self._submit_proposal(self._proposals(events)[0])
        self.assertEqual(len(self.jobs.list()), 1)
        self.jobs.run_once()
        self.assertEqual(self.runninghub.submit_calls, 1)

    def test_lyrics_draft_can_show_proposal_without_submitting(self):
        self.llm.rounds = [
            {"text": "[Verse]\n路灯陪着晚归的人", "calls": [generation_call("call-draft")]},
            {"text": "参数已就绪，确认歌词后点「开始生成」。", "calls": []},
        ]
        _, events = self.chat("先写段词", request_id="lyrics-gate")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self.assertEqual(len(self._proposals(events)), 1)

        # 用户明确确认后，助手出提案；用户点击「开始生成」才登记任务
        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-after-confirm")]},
            {"text": "任务已登记。", "calls": []},
        ]
        _, events = self.chat("提交", request_id="lyrics-confirm")
        self.assertEqual(len(self.jobs.list()), 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self._submit_proposal(self._proposals(events)[0])
        self.assertEqual(len(self.jobs.list()), 1)

    def test_lyrics_first_with_submit_command_shows_proposal_without_submitting(self):
        # 同一句既说“先出歌词”又带“生成吧”：可以先给歌词并出提案，但不点击就不提交
        self.llm.rounds = [
            {"text": "[Verse]\n先出这版歌词", "calls": [generation_call("call-draft")]},
            {"text": "歌词和参数已就绪，点「开始生成」才会提交。", "calls": []},
        ]
        _, events = self.chat("先出歌词，生成吧", request_id="lyrics-first-gate")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self.assertEqual(len(self._proposals(events)), 1)

        # 下一轮用户单独确认后，助手出提案；点击「开始生成」才登记
        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-after-confirm")]},
            {"text": "任务已登记。", "calls": []},
        ]
        _, events = self.chat("生成", request_id="lyrics-first-confirm")
        self.assertEqual(len(self.jobs.list()), 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self._submit_proposal(self._proposals(events)[0])
        self.assertEqual(len(self.jobs.list()), 1)

    def test_explicit_generation_duplicate_tool_calls_submit_only_once(self):
        self.llm.rounds = [
            {
                "text": "按这个方向来。",
                "calls": [
                    generation_call("call-a"),
                    generation_call("call-b", title="不应重复"),
                ],
            },
            {"text": "任务已登记，等待云端处理。", "calls": []},
        ]
        _, events = self.chat("开始生成一首《夜路》", request_id="explicit-once")
        # 助手只出提案、不建任务；同轮两次不同参数调用各出一份提案，都不扣费
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)
        completed_tools = [event for event in events if event["type"] == "tool.complete"]
        self.assertEqual(len(completed_tools), 2)
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 2)
        self.assertEqual(proposals[0]["summary"]["title"], "夜路")
        self.assertEqual(proposals[1]["summary"]["title"], "不应重复")
        self.assertEqual(len([event for event in events if event["type"] == "generation.updated"]), 0)

        # 用户点击「开始生成」后才登记一次任务
        job = self._submit_proposal(self._proposals(events)[0])
        jobs = self.jobs.list()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].request.title, "夜路")
        self.assertEqual(job["request"]["title"], "夜路")
        self.jobs.run_once()
        self.assertEqual(self.runninghub.submit_calls, 1)
        self.jobs.run_once()
        self.assertEqual(self.runninghub.submit_calls, 1)

    def test_invalid_model_parameters_return_real_error_without_job(self):
        self.llm.rounds = [
            {"text": "", "calls": [generation_call(steps=999)]},
            {"text": "steps 超出范围，未提交任务。", "calls": []},
        ]
        _, events = self.chat("来一版", request_id="invalid-params")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)
        error = next(event for event in events if event["type"] == "tool.error")
        self.assertIn("生成参数无效", error["error"])
        self.assertIn("steps", error["error"])
        self.assertIn("未提交", "".join(event.get("delta", "") for event in events))

    def test_runninghub_failure_is_returned_by_status_tool(self):
        self.runninghub.submit_error = RunningHubError("模拟额度不足")
        job = self.jobs.create(job_body(request_id="failed-submit"))
        self.jobs.run_once()
        self.assertEqual(self.jobs.get(job.id).status, "failed")
        self.llm.rounds = [
            {"text": "", "calls": [tool_call("get_status")]},
            {"text": "提交失败：模拟额度不足，请检查账户。", "calls": []},
        ]
        _, events = self.chat("任务怎么样了", request_id="status-after-failure")
        updates = [event for event in events if event["type"] == "generation.updated"]
        self.assertEqual(updates[-1]["job"]["status"], "failed")
        self.assertEqual(updates[-1]["job"]["error"], "模拟额度不足")
        self.assertIn("模拟额度不足", "".join(event.get("delta", "") for event in events))
        self.assertEqual(self.runninghub.submit_calls, 1)

    def test_status_by_song_reports_failure_stage_and_recovery(self):
        self.runninghub.submit_error = RunningHubError("模拟额度不足")
        self.jobs.create(job_body(title="星痕", request_id="failed-song"))
        self.jobs.run_once()
        self.llm.rounds = [
            {"text": "", "calls": [tool_call("get_status", {"song": "星痕"})]},
            {"text": "《星痕》提交失败：模拟额度不足。", "calls": []},
        ]
        _, events = self.chat("星痕为什么失败", request_id="status-by-song")
        output = next(event for event in events if event["type"] == "tool.complete")["output"]
        job = output["jobs"][0]
        self.assertEqual(job["song_title"], "星痕")
        self.assertEqual(job["diagnosis"]["stage"], "提交")
        self.assertTrue(job["diagnosis"]["retryable"])
        self.assertTrue(job["diagnosis"]["next_actions"])
        self.assertIn("模拟额度不足", job["diagnosis"]["reason"])

    def create_ready_song(self):
        self.runninghub.queries.append(
            {
                "status": "SUCCESS",
                "results": [{"nodeId": "41", "url": "https://cdn.myqcloud.com/a.mp3"}],
            }
        )
        job = self.jobs.create(job_body(title="归途", request_id="ready-song"))
        self.jobs.run_once()
        self.jobs.run_once()
        return job

    def test_alignment_retry_request_is_not_treated_as_lyrics_draft(self):
        for text in (
            "重新计算《归途》的歌词",
            "重新对齐归途这首歌的歌词",
            "这首歌歌词对齐失败了，重新算一下",
            "重算这首歌的歌词",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_lyrics_only_request(text))
        self.assertTrue(is_lyrics_only_request("先给我写段歌词"))
        self.assertFalse(is_lyrics_only_request("修改《归途》的 LRC 文件"))
        self.assertFalse(is_lyrics_only_request("把这首诗的歌词文件改一下"))

    def test_software_help_questions_are_not_lyrics_drafts(self):
        for text in (
            "API 的获得与设置",
            "大模型的 URL 和模型名怎么填",
            "桌面歌词怎么打开",
            "手动修改歌词时间怎么操作",
            "自动对齐歌词失败怎么办",
            "CPU 和 CUDA 怎么选",
            "哪些用本地算力哪些用云端算力",
            "歌曲时长有什么限制",
            "small、medium、large-v3 有什么区别",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_lyrics_only_request(text), text)
        self.assertTrue(is_lyrics_only_request("帮我改一下这句歌词"))
        self.assertTrue(is_lyrics_only_request("先给我写段歌词"))

        from app.assistant_knowledge import APP_HELP

        for topic in ("RunningHub", "Base URL", "桌面歌词", "CUDA", "0.5 秒", "300 秒"):
            self.assertIn(topic, APP_HELP)

    def test_lyrics_and_title_request_waits_for_confirmation(self):
        text = "重新生成一首中文女声流行音乐，思念主题，帮我写歌词和歌名，押韵一些"
        self.assertTrue(is_lyrics_only_request(text), text)
        self.assertFalse(has_explicit_generation_intent(text), text)
        self.assertTrue(is_lyrics_only_request("帮我写歌词和歌名，先看看"))
        self.assertFalse(has_explicit_generation_intent("帮我写歌词和歌名，先看看"))
        # 同一句里出现明确提交指令时仍然允许提交
        self.assertFalse(is_lyrics_only_request("歌词和歌名可以，生成吧"))
        self.assertTrue(has_explicit_generation_intent("歌词和歌名可以，生成吧"))

    def test_retry_lyrics_alignment_requeues_song_without_new_job(self):
        job = self.create_ready_song()
        self.archive.record_lyrics(
            job.song_id, "failed", updated_at="2026-01-01T00:00:00Z", error="对齐失败"
        )
        self.llm.rounds = [
            {
                "text": "",
                "calls": [tool_call("retry_lyrics_alignment", {"song": "归途"}, "align-1")],
            },
            {"text": "已重新开始对齐《归途》的歌词。", "calls": []},
        ]
        _, events = self.chat("重新计算归途这首歌的歌词", request_id="align-retry")
        output = next(event for event in events if event["type"] == "tool.complete")["output"]
        self.assertTrue(output["ok"])
        self.assertTrue(output["queued"])
        song_event = next(event for event in events if event["type"] == "song.updated")
        self.assertEqual(song_event["song"]["id"], job.song_id)
        manifest = self.archive.read_manifest(self.data_dir / "music" / job.song_id)
        self.assertEqual(manifest["lyrics_status"], "pending")
        # 只重新排队本地对齐，不新增 RunningHub 任务
        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(self.runninghub.submit_calls, 1)
        system_notes = [
            message["content"]
            for message in self.llm.requests[0]["messages"]
            if message["role"] == "system"
        ]
        self.assertFalse(any("只要求歌词草稿" in note for note in system_notes))

    def test_retry_lyrics_alignment_unknown_song_reports_error(self):
        self.create_ready_song()
        self.llm.rounds = [
            {"text": "", "calls": [tool_call("retry_lyrics_alignment", {"song": "不存在的歌"})]},
            {"text": "没找到这首歌。", "calls": []},
        ]
        _, events = self.chat("重新计算不存在的歌的歌词", request_id="align-missing")
        error = next(event for event in events if event["type"] == "tool.error")
        self.assertIn("没找到", error["error"])
        self.assertEqual(self.runninghub.submit_calls, 1)

    def test_lrc_tools_read_and_update_song_file(self):
        job = self.create_ready_song()
        self.llm.rounds = [
            {"text": "", "calls": [tool_call("get_song_lrc", {"song": "归途"}, "lrc-read")]},
            {
                "text": "",
                "calls": [
                    tool_call(
                        "update_song_lrc",
                        {"song": "归途", "lrc": "[00:00.00]第一行\n[00:05.00]第二行\n"},
                        "lrc-write",
                    )
                ],
            },
            {"text": "已保存歌词文件。", "calls": []},
        ]
        _, events = self.chat("修改归途的歌词文件，改成两行", request_id="lrc-edit")
        completed = [event for event in events if event["type"] == "tool.complete"]
        self.assertEqual(completed[0]["output"]["lrc"], "")
        self.assertEqual(completed[1]["output"]["line_count"], 2)
        self.assertEqual(completed[1]["output"]["status"], "ready")
        target = self.data_dir / "music" / job.song_id
        lrc_paths = list(target.glob("*.lrc"))
        self.assertEqual(len(lrc_paths), 1)
        self.assertEqual(
            lrc_paths[0].read_text(encoding="utf-8"),
            "[00:00.00]第一行\n[00:05.00]第二行\n",
        )
        manifest = self.archive.read_manifest(target)
        self.assertEqual(manifest["lyrics_status"], "ready")
        self.assertTrue([event for event in events if event["type"] == "song.updated"])
        self.assertEqual(self.runninghub.submit_calls, 1)

    def test_get_song_lrc_source_original_reads_generation_lyrics(self):
        self.create_ready_song()  # 原始歌词为 "line one\nline two"
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "update_song_lrc",
                        {"song": "归途", "lrc": "[00:00.00]改过的一行\n[00:05.00]改过的二行\n"},
                        "lrc-write-custom",
                    )
                ],
            },
            {
                "text": "",
                "calls": [tool_call("get_song_lrc", {"song": "归途", "source": "original"}, "lrc-original")],
            },
            {
                "text": "",
                "calls": [tool_call("get_song_lrc", {"song": "归途"}, "lrc-current")],
            },
            {
                "text": "",
                "calls": [tool_call("get_song_lrc", {"song": "归途", "source": "bogus"}, "lrc-bogus")],
            },
            {"text": "已读取。", "calls": []},
        ]
        _, events = self.chat("看看归途现在的歌词和原歌词", request_id="lrc-source")
        completed = [event for event in events if event["type"] == "tool.complete"]

        # source=original 返回生成时提交的原始歌词，不受手动改词影响
        original = completed[1]["output"]
        self.assertEqual(original["source"], "original")
        self.assertEqual(original["lyrics"], "line one\nline two")
        self.assertNotIn("[00:", original["lyrics"])

        # 默认 source=current 返回当前 .lrc（已被改过）
        current = completed[2]["output"]
        self.assertEqual(current["source"], "current")
        self.assertIn("改过的一行", current["lrc"])
        self.assertNotEqual(current["lrc"], original["lyrics"])

        # 非法 source 直接报错，不读任何内容
        error = next(event for event in events if event["type"] == "tool.error")
        self.assertIn("source 只能是 current 或 original", error["error"])

    def test_update_lrc_rejects_invalid_text_without_writing(self):
        self.create_ready_song()
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call("update_song_lrc", {"song": "归途", "lrc": "不是 LRC"}, "lrc-bad")
                ],
            },
            {"text": "格式不对，未保存。", "calls": []},
        ]
        _, events = self.chat("把归途的 LRC 文件改成不是 LRC", request_id="lrc-invalid")
        error = next(event for event in events if event["type"] == "tool.error")
        self.assertIn("LRC 格式无效", error["error"])
        self.assertFalse(list((self.data_dir / "music").rglob("*.lrc")))

    def test_natural_language_play_and_stop_emit_existing_contract(self):
        job = self.create_ready_song()
        self.llm.rounds = [
            {"text": "", "calls": [tool_call("play_song", {"song": "最新一首"}, "play-1")]},
            {"text": "已发送《归途》播放事件。", "calls": []},
        ]
        _, events = self.chat("播放最新一首", request_id="play-latest")
        playback = next(event for event in events if event["type"] == "playback")
        self.assertEqual(playback["event"], {"type": "play", "song_id": job.song_id})

        self.llm.rounds = [
            {"text": "", "calls": [tool_call("stop_playback", call_id="stop-1")]},
            {"text": "已发送停止事件。", "calls": []},
        ]
        _, events = self.chat("别放了", request_id="stop-current")
        playback = next(event for event in events if event["type"] == "playback")
        self.assertEqual(playback["event"], {"type": "stop"})

    def test_regenerate_song_tool_creates_numbered_version(self):
        original = self.jobs.create(job_body(request_id="original"))
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "regenerate_song",
                        {"song": "my: song?"},
                        "call-regenerate",
                    )
                ],
            },
            {"text": "已重新提交《my: song? (2)》，旧版本保留。", "calls": []},
        ]
        _, events = self.chat("把 my: song? 重新生成一版", request_id="regenerate-song")

        # 助手只出重做提案、不登记；提案指向原歌曲，参数齐全
        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(self.runninghub.submit_calls, 0)
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["type"], "regenerate")
        self.assertEqual(proposals[0]["song_id"], original.song_id)
        self.assertEqual(
            len([event for event in events if event["type"] == "generation.updated"]), 0
        )

        # 用户点击「开始生成」后才登记新版本
        job = self._submit_proposal(proposals[0])
        jobs = self.jobs.list()
        self.assertEqual(len(jobs), 2)
        self.assertEqual(
            sorted(j.request.title for j in jobs),
            ["my: song?", "my: song? (2)"],
        )
        regenerated = next(j for j in jobs if j.song_id != original.song_id)
        self.assertNotEqual(regenerated.request.seed, original.request.seed)
        self.assertEqual(job["request"]["title"], "my: song? (2)")
        self.assertEqual(self.runninghub.submit_calls, 0)

    def test_regenerate_song_uses_confirmed_lyrics_and_fixed_duration(self):
        original = self.jobs.create(job_body(request_id="original-confirmed"))
        new_lyrics = (
            "[Intro]\n"
            "[Verse]\n天还没亮\n鞋底磨破\n别人笑我\n我咬着牙\n"
            "[Pre-Chorus]\n别说来不及\n我这条命\n"
            "[Chorus]\n不回头的人\n一路都是光\n摔多少次\n就爬多少次上\n"
            "[Outro]"
        )
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "regenerate_song",
                        {
                            "song": "my: song?",
                            "lyrics": new_lyrics,
                            "style": "gritty rock, 128 BPM",
                            "duration_seconds": 60,
                        },
                        "call-regenerate-confirmed",
                    )
                ],
            },
            {"text": "已按新参数重新提交《my: song? (2)》。", "calls": []},
        ]
        _, events = self.chat("把 my: song? 重新生成一版", request_id="regenerate-confirmed")

        # 提案已带确认的新歌词 + 固定时长（无论模型传多少都固定 300 秒）
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(proposal["params"]["lyrics"], new_lyrics)
        self.assertIn("128 BPM", proposal["params"]["style"])
        self.assertEqual(proposal["params"]["duration_seconds"], 300)
        self.assertEqual(proposal["summary"]["duration_seconds"], 300)
        self.assertEqual(proposal["summary"]["bpm"], 128.0)
        self.assertEqual(len(self.jobs.list()), 1)

        # 点击提交后登记，实际任务参数与提案一致
        self._submit_proposal(proposal)
        jobs = self.jobs.list()
        self.assertEqual(len(jobs), 2)
        regenerated = next(j for j in jobs if j.song_id != original.song_id)
        self.assertEqual(regenerated.request.lyrics, new_lyrics)
        self.assertIn("128 BPM", regenerated.request.style)
        self.assertEqual(regenerated.request.duration_seconds, 300)
        self.assertEqual(regenerated.request.title, "my: song? (2)")

    def _seed_song_lrc(self, song_id, body_lines):
        """直接给某首已完成歌曲写一份 LRC 文件，作为歌词来源。"""
        from app.lrc import parse_lrc

        lrc_text = "".join(
            f"[{index // 12:02d}:{index % 12 * 5:02d}.00]{line}\n"
            for index, line in enumerate(body_lines)
        )
        target = self.archive.song_dir(song_id)
        manifest = self.archive.read_manifest(target)
        lrc_name = Path(manifest["audio"]).with_suffix(".lrc").name
        (target / lrc_name).write_text(lrc_text, encoding="utf-8")
        self.archive.record_lyrics(
            song_id,
            "ready",
            updated_at="2026-01-01T00:00:00Z",
            lines=parse_lrc(lrc_text),
            lrc_name=lrc_name,
        )

    def test_generate_lyrics_from_song_auto_corrects_stale_lyrics(self):
        source = self.create_ready_song()  # 《归途》
        source_body = ["第一行词", "第二行词", "第三行词"]
        self._seed_song_lrc(source.song_id, source_body)
        stale = "[Intro]\n[Verse]\n旧的第一行\n旧的第二行\n旧的第三行\n[Outro]"
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "不回头的人 加长版 (6)",
                            "style": "gritty rock, 138 BPM",
                            "lyrics": stale,
                            "lyrics_from_song": "归途",
                            "cot": "full",
                            "steps": 32,
                            "cfg": 2.0,
                            "seed": 1,
                        },
                        "call-gen-stale",
                    )
                ],
            },
            {"text": "已按最新歌词登记。", "calls": []},
        ]
        _, events = self.chat("开始生成，用《归途》的歌词", request_id="gen-stale")
        # 助手只出提案、不登记；提案歌词已被自审校正为磁盘最新 LRC
        self.assertEqual(
            [j for j in self.jobs.list() if j.song_id != source.song_id], []
        )
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(_body_lines(proposal["params"]["lyrics"]), source_body)
        self.assertIn("[Verse]", proposal["params"]["lyrics"])
        self.assertNotIn("旧的第一行", proposal["params"]["lyrics"])
        completed = next(e for e in events if e["type"] == "tool.complete")
        audit = completed["output"]["audit"]
        self.assertTrue(audit["checked"])
        self.assertTrue(audit["lyrics_corrected"])
        self.assertFalse(audit["body_matched"])
        self.assertEqual(audit["source_song"], "归途")
        self.assertEqual(audit["source_line_count"], 3)
        self.assertEqual(audit["submitted_line_count"], 3)
        # 用户点击提交：再次自审后登记，歌词仍是最新 LRC（段落标记保留）
        self._submit_proposal(proposal)
        new_jobs = [j for j in self.jobs.list() if j.song_id != source.song_id]
        self.assertEqual(len(new_jobs), 1)
        self.assertEqual(_body_lines(new_jobs[0].request.lyrics), source_body)
        self.assertIn("[Verse]", new_jobs[0].request.lyrics)
        self.assertNotIn("旧的第一行", new_jobs[0].request.lyrics)

    def test_generate_lyrics_from_song_matched_passes_unchanged(self):
        source = self.create_ready_song()
        source_body = ["第一行词", "第二行词", "第三行词"]
        self._seed_song_lrc(source.song_id, source_body)
        matched = "[Intro]\n[Verse]\n第一行词\n第二行词\n第三行词\n[Outro]"
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "新歌",
                            "style": "pop, 120 BPM",
                            "lyrics": matched,
                            "lyrics_from_song": "归途",
                            "cot": "full",
                            "steps": 32,
                            "cfg": 2.0,
                            "seed": 2,
                        },
                        "call-gen-match",
                    )
                ],
            },
            {"text": "已登记。", "calls": []},
        ]
        _, events = self.chat("开始生成，用《归途》的歌词", request_id="gen-match")
        # 助手只出提案、不登记；歌词与最新 LRC 一致，自审判定通过不改写
        self.assertEqual(
            [j for j in self.jobs.list() if j.song_id != source.song_id], []
        )
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(proposal["params"]["lyrics"], matched)
        audit = next(e for e in events if e["type"] == "tool.complete")["output"]["audit"]
        self.assertTrue(audit["body_matched"])
        self.assertFalse(audit["lyrics_corrected"])
        # 点击提交后登记，歌词保持不变
        self._submit_proposal(proposal)
        new_jobs = [j for j in self.jobs.list() if j.song_id != source.song_id]
        self.assertEqual(len(new_jobs), 1)
        self.assertEqual(new_jobs[0].request.lyrics, matched)

    def test_click_submits_exactly_the_reviewed_params_without_reaudit(self):
        # 点击「开始生成」= 直接按已展示参数提交：即使出提案后源歌曲 LRC 又变了，
        # 提交的仍是用户看到的那版歌词，不会在点击时被静默改写。
        source = self.create_ready_song()
        shown_body = ["展示时第一行", "展示时第二行"]
        self._seed_song_lrc(source.song_id, shown_body)
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "夜路",
                            "style": "dream pop, 84 bpm",
                            "lyrics": "[Verse]\n旧歌词",
                            "lyrics_from_song": "归途",
                            "cot": "full",
                            "steps": 32,
                            "cfg": 1.0,
                            "seed": 9,
                        },
                        "call-wysiwyg",
                    )
                ],
            },
            {"text": "参数已就绪。", "calls": []},
        ]
        _, events = self.chat("开始生成，用《归途》的歌词", request_id="wysiwyg")
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(_body_lines(proposal["params"]["lyrics"]), shown_body)

        # 用户看提案期间，源歌曲 LRC 被改成另一版
        self._seed_song_lrc(source.song_id, ["点击后新第一行", "点击后新第二行"])

        self._submit_proposal(proposal)
        new_jobs = [j for j in self.jobs.list() if j.song_id != source.song_id]
        self.assertEqual(len(new_jobs), 1)
        # 提交的是展示时的歌词，而不是点击时磁盘上的最新 LRC
        self.assertEqual(_body_lines(new_jobs[0].request.lyrics), shown_body)

    def test_generate_auto_detects_source_song_and_corrects(self):
        source = self.create_ready_song()
        source_body = ["第一行词", "第二行词", "第三行词"]
        self._seed_song_lrc(source.song_id, source_body)
        # 第一轮：只要歌词草稿，引用带歌曲 ID 的来源歌
        self.llm.rounds = [
            {
                "text": (
                    f"《归途》（歌曲 ID：{source.song_id}）的歌词我读出来了，"
                    "要用的歌词我先列在这里。"
                ),
                "calls": [],
            },
        ]
        response, _ = self.chat(
            f"读取《归途》（歌曲 ID：{source.song_id}）的手动修改后的歌词，先给我看看",
            request_id="detect-turn-1",
        )
        conversation_id = response.headers["x-conversation-id"]
        # 第二轮：用户只说“生成”，模型忘了传 lyrics_from_song，还传了旧歌词
        stale = "[Verse]\n旧的第一行\n旧的第二行\n旧的第三行"
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "不回头的人 加长版 (6)",
                            "style": "gritty rock, 138 BPM",
                            "lyrics": stale,
                            "cot": "full",
                            "steps": 32,
                            "cfg": 2.0,
                            "seed": 3,
                        },
                        "call-gen-auto",
                    )
                ],
            },
            {"text": "已登记。", "calls": []},
        ]
        _, events = self.chat("生成", request_id="detect-turn-2", conversation_id=conversation_id)
        # 助手只出提案、不登记；提案从对话上下文自动识别来源歌并校正为最新 LRC
        self.assertEqual(
            [j for j in self.jobs.list() if j.song_id != source.song_id], []
        )
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(_body_lines(proposal["params"]["lyrics"]), source_body)
        audit = next(e for e in events if e["type"] == "tool.complete")["output"]["audit"]
        self.assertTrue(audit["checked"])
        self.assertTrue(audit["lyrics_corrected"])
        self.assertEqual(audit["source_song_id"], source.song_id)
        # 点击提交：提案已带校正后歌词，登记的任务歌词一致
        self._submit_proposal(proposal)
        new_jobs = [j for j in self.jobs.list() if j.song_id != source.song_id]
        self.assertEqual(len(new_jobs), 1)
        self.assertEqual(_body_lines(new_jobs[0].request.lyrics), source_body)

    def test_regenerate_uses_lyrics_from_song_lrc(self):
        source = self.create_ready_song()  # 《归途》原任务歌词为默认两行
        source_body = ["新词一", "新词二", "新词三"]
        self._seed_song_lrc(source.song_id, source_body)
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "regenerate_song",
                        {"song": "归途", "lyrics_from_song": "归途"},
                        "call-regen-src",
                    )
                ],
            },
            {"text": "已重新提交。", "calls": []},
        ]
        _, events = self.chat("跑吧，重新生成归途，用它现在最新的歌词", request_id="regen-src")
        # 助手只出重做提案、不登记；提案歌词已被自审校正为最新 LRC
        self.assertEqual(len(self.jobs.list()), 1)
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        proposal = proposals[0]
        self.assertEqual(_body_lines(proposal["params"]["lyrics"]), source_body)
        self.assertEqual(proposal["params"]["duration_seconds"], 300)
        audit = next(e for e in events if e["type"] == "tool.complete")["output"]["audit"]
        self.assertTrue(audit["checked"])
        self.assertTrue(audit["lyrics_corrected"])
        # 点击提交：再次自审后登记，歌词仍是最新 LRC
        self._submit_proposal(proposal)
        jobs = self.jobs.list()
        self.assertEqual(len(jobs), 2)
        regenerated = next(j for j in jobs if j.song_id != source.song_id)
        self.assertEqual(_body_lines(regenerated.request.lyrics), source_body)
        self.assertEqual(regenerated.request.duration_seconds, 300)

    def test_generate_lyrics_from_song_missing_blocks_submission(self):
        self.create_ready_song()
        before = len(self.jobs.list())
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    tool_call(
                        "generate_music",
                        {
                            "title": "新歌",
                            "style": "pop, 120 BPM",
                            "lyrics": "[Verse]\n随便",
                            "lyrics_from_song": "不存在的歌",
                            "cot": "full",
                            "steps": 32,
                            "cfg": 2.0,
                            "seed": 4,
                        },
                        "call-gen-missing",
                    )
                ],
            },
            {"text": "找不到来源歌。", "calls": []},
        ]
        _, events = self.chat("开始生成，用不存在的歌的歌词", request_id="gen-missing")
        self.assertEqual(len(self.jobs.list()), before)
        error = next(e for e in events if e["type"] == "tool.error")
        self.assertIn("lyrics_from_song", error["error"])

    def test_natural_language_song_request_submits_once(self):
        self.llm.rounds = [
            {"text": "我会直接为你创作。", "calls": [generation_call()]},
            {"text": "任务已登记，等待云端处理。", "calls": []},
        ]
        _, events = self.chat("我只是想要一首歌，曲风歌词什么的随便", request_id="natural-song-request")
        self.assertEqual(len(self.jobs.list()), 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        self._submit_proposal(self._proposals(events)[0])
        self.assertEqual(len(self.jobs.list()), 1)
        self.jobs.run_once()
        self.assertEqual(self.runninghub.submit_calls, 1)

    def test_generation_intent_requires_current_explicit_command(self):
        for text in (
            "讨论如何生成一首歌",
            "先不要生成",
            "可以生成吗",
            "我们聊聊开始创作的方法",
            "我不想要一首歌",
            "先别写歌",
            "教我写一首歌",
            "先给我写段歌词",
            "写段歌词看看",
            "帮我写首歌的歌词",
            "歌词先发我看看",
            "不要重新提交",
            "先别重新生成",
            "再写一段歌词",
            "先出歌词",
            "先写段词",
            "先出词",
            "词先给我",
            "先填个词",
            "好的",
            "可以",
            "先别跑吧",
            # 同一句同时带“先出歌词”和提交口令：仍不算明确生成，必须等下一轮确认
            "先出歌词，生成吧",
            "先给我看歌词然后提交",
            "先写段歌词，直接生成",
            "先出词，跑吧",
        ):
            with self.subTest(text=text):
                self.assertFalse(has_explicit_generation_intent(text))
        # 上述“先出歌词 + 提交口令”的句子同时必须被判为只出歌词草稿
        for text in (
            "先出歌词，生成吧",
            "先给我看歌词然后提交",
            "先写段歌词，直接生成",
            "先出词，跑吧",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_lyrics_only_request(text))
        for text in (
            "开始",
            "生成",
            "生成吧",
            "提交",
            "提交吧",
            "跑吧",
            "开跑",
            "开始生成这首",
            "来一版",
            "那就跑一版",
            "我只是想要一首歌，曲风歌词什么的随便",
            "帮我写一首歌",
            "给我创作一首歌",
            "给我一首3分钟左右的日语治愈系女声歌曲",
            "随便来一首",
            "把星痕再次提交一次",
            "重新提交一版",
            "重新生成",
            "重跑一版",
        ):
            with self.subTest(text=text):
                self.assertTrue(has_explicit_generation_intent(text))
        self.assertEqual(
            TOOL_NAMES,
            {
                "generate_music",
                "regenerate_song",
                "get_status",
                "cancel_generation",
                "play_song",
                "stop_playback",
                "get_song_info",
                "retry_lyrics_alignment",
                "get_song_lrc",
                "update_song_lrc",
            },
        )

    def test_short_affirmative_after_confirmation_request_is_explicit(self):
        prompt = "要真做的话，我现在重新提交一次，你说「跑吧」我就提交。"
        self.assertTrue(has_explicit_generation_intent("跑吧", prompt))
        self.assertTrue(has_explicit_generation_intent("好", prompt))
        self.assertTrue(has_explicit_generation_intent("可以", prompt))
        # 助手没有请求确认时，模糊应答不能触发付费提交
        self.assertFalse(has_explicit_generation_intent("好", "这首古筝铺得不错。"))
        self.assertFalse(has_explicit_generation_intent("可以", None))
        # 明确拒绝仍然优先
        self.assertFalse(has_explicit_generation_intent("先别跑吧", prompt))

    def test_confirm_word_after_assistant_prompt_submits_job(self):
        self.llm.rounds = [
            {"text": "要真做的话，我现在重新提交一次，你说「跑吧」我就提交。", "calls": []},
        ]
        response, _ = self.chat("先讨论一下这版", request_id="confirm-ask")
        conversation_id = response.headers["X-Conversation-Id"]

        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-confirm")]},
            {"text": "任务已登记。", "calls": []},
        ]
        _, events = self.chat("跑吧", request_id="confirm-run", conversation_id=conversation_id)
        # 助手只出提案、不登记；提案带「开始生成」按钮语义
        self.assertEqual(len(self.jobs.list()), 0)
        self.assertFalse([event for event in events if event["type"] == "tool.error"])
        completed = next(event for event in events if event["type"] == "tool.complete")
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["type"], "generate")
        self.assertEqual(completed["output"]["state"], "confirmation_required")
        self.assertEqual(proposals[0]["summary"]["title"], "夜路")
        # 用户点击「开始生成」后才登记任务
        job = self._submit_proposal(proposals[0])
        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(job["id"], self.jobs.list()[0].id)
        self.assertEqual(job["status"], "queued")

    def test_submit_proposal_endpoint_validates_at_boundary_and_rejects_invalid(self):
        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-submit-unit")]},
            {"text": "参数已就绪。", "calls": []},
        ]
        _, events = self.chat("开始生成一首《夜路》", request_id="submit-unit")
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(len(self.jobs.list()), 0)

        # 合法提交：重新校验后建任务，时长固定 300 秒
        job = self._submit_proposal(proposals[0])
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["request"]["duration_seconds"], 300)
        self.assertEqual(len(self.jobs.list()), 1)

        # 缺少 params → 400，不新增任务
        missing = self.client.post(
            "/api/assistant/generate", json={"proposal": {"type": "generate"}}
        )
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(len(self.jobs.list()), 1)

        # 参数非法（steps 越界）→ 400，不新增任务
        bad_params = dict(proposals[0])
        bad_params["params"] = {**bad_params["params"], "steps": 999}
        invalid = self.client.post(
            "/api/assistant/generate", json={"proposal": bad_params}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(len(self.jobs.list()), 1)

        # 未知提案类型 → 400
        unknown = self.client.post(
            "/api/assistant/generate",
            json={"proposal": {"type": "bogus", "params": {}}},
        )
        self.assertEqual(unknown.status_code, 400)
        self.assertEqual(len(self.jobs.list()), 1)

    def test_submit_proposal_clears_persisted_proposal_to_prevent_double_submit(self):
        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-persist")]},
            {"text": "参数已就绪。", "calls": []},
        ]
        response, events = self.chat("开始生成一首《夜路》", request_id="persist-submit")
        conversation_id = response.headers["x-conversation-id"]
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)

        # 未提交时，持久化记录里仍保留提案、没有任务号
        stored = self.client.get(f"/api/assistant/conversations/{conversation_id}").json()
        tool = stored["messages"][-1]["tools"][0]
        self.assertIsNotNone(tool.get("proposal"))
        self.assertIsNone(tool.get("job_id"))

        # 带上 conversation_id + tool_call_id 提交后，提案被清除、任务被登记
        submit = self.client.post(
            "/api/assistant/generate",
            json={
                "proposal": proposals[0],
                "conversation_id": conversation_id,
                "tool_call_id": "call-persist",
            },
        )
        self.assertEqual(submit.status_code, 200, submit.text)
        stored = self.client.get(f"/api/assistant/conversations/{conversation_id}").json()
        tool = stored["messages"][-1]["tools"][0]
        self.assertIsNone(tool.get("proposal"))
        self.assertEqual(tool.get("job_id"), submit.json()["id"])
        self.assertEqual(tool.get("state"), "queued")

    def test_unconfirmed_short_affirmative_only_shows_proposal(self):
        for index, text in enumerate(("好", "可以")):
            with self.subTest(text=text):
                self.llm.rounds = [
                    {"text": "", "calls": [generation_call(f"call-{index}")]},
                    {"text": "参数已就绪，请点击「开始生成」。", "calls": []},
                ]
                _, events = self.chat(text, request_id=f"short-{index}")
                self.assertEqual(self.jobs.list(), [])
                self.assertEqual(self.runninghub.submit_calls, 0)
                self.assertFalse([event for event in events if event["type"] == "tool.error"])
                proposals = self._proposals(events)
                self.assertEqual(len(proposals), 1)
                self.assertEqual(proposals[0]["type"], "generate")
                completed = [event for event in events if event["type"] == "tool.complete"]
                self.assertIn("开始生成", completed[0]["output"]["confirm_words"])

    def test_identical_generate_calls_in_one_round_are_deduplicated(self):
        self.llm.rounds = [
            {
                "text": "",
                "calls": [
                    generation_call("call-same-a"),
                    generation_call("call-same-b"),
                ],
            },
            {"text": "任务已登记。", "calls": []},
        ]
        _, events = self.chat("开始生成一首《夜路》", request_id="same-round-dedupe")
        # 助手只出提案、不建任务；同轮相同调用被缓存去重，不会产生多个任务
        self.assertEqual(len(self.jobs.list()), 0)
        completed = [event for event in events if event["type"] == "tool.complete"]
        self.assertEqual(len(completed), 2)
        self.assertFalse(completed[0]["output"].get("deduplicated"))
        self.assertTrue(completed[1]["output"]["deduplicated"])
        self.assertEqual(len(self._proposals(events)), 2)
        self.assertEqual(
            len([event for event in events if event["type"] == "generation.updated"]), 0
        )
        # 点击其中一份提案只登记一个任务
        self._submit_proposal(self._proposals(events)[0])
        self.assertEqual(len(self.jobs.list()), 1)

    def test_proposal_claim_without_tool_call_forces_retry(self):
        # 弱模型只口头声称“提案/按钮已生成”，实际没调用工具：服务端应强制重试一次并真正出提案
        self.llm.rounds = [
            {"text": "提案已经准备好，按钮应该已经出现在这条消息下方。", "calls": []},
            {"text": "", "calls": [generation_call("call-proposal-retry")]},
            {"text": "参数已就绪，请点击「开始生成」。", "calls": []},
        ]
        _, events = self.chat("凌晨四点那首继续", request_id="proposal-retry")
        proposals = self._proposals(events)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["type"], "generate")

    def test_proposal_claim_without_tool_call_gets_correction(self):
        # 重试后仍然只说不做：必须追加更正，不能让用户继续空等按钮
        self.llm.rounds = [
            {"text": "提案已生成，按钮已经出现。", "calls": []},
            {"text": "现在正式出提案，按钮已经出现。", "calls": []},
        ]
        _, events = self.chat("还是没有弹出按钮", request_id="proposal-correction")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertEqual(deltas.count("本轮没有真正调用生成工具"), 1)

    def test_negative_history_answer_does_not_get_correction(self):
        self.llm.rounds = [
            {"text": "没有查到该任务，不能确认它已提交。", "calls": []}
        ]
        _, events = self.chat("任务 67f5baad 已经提交了吧？", request_id="safe-history")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertNotIn("更正", deltas)

    def test_task_number_refusal_does_not_get_correction(self):
        self.llm.rounds = [
            {"text": "没有真实任务号可以给；我不会编造或复用历史任务号。", "calls": []}
        ]
        _, events = self.chat("直接告诉我任务号", request_id="safe-task-id")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertNotIn("更正", deltas)

    def test_not_clicked_proposal_is_not_button_complaint(self):
        conversation = self.assistant.conversations.create()
        self.assistant.conversations.append_turn(
            conversation["id"], request_id="pp-1", user_text="生成一首《夜路》"
        )
        self.assistant.conversations.append_assistant(
            conversation["id"],
            "提案已就绪。",
            "assistant-pp-1",
            tools=[
                {
                    "tool": "generate_music",
                    "status": "complete",
                    "detail": "",
                    "proposal": {
                        "type": "generate",
                        "params": {"title": "夜路"},
                        "summary": {"title": "夜路"},
                    },
                }
            ],
        )
        self.llm.rounds = [{"text": "提案还在，没有提交。", "calls": []}]
        self.chat(
            "刚才那个提案呢，我没点",
            request_id="pp-2",
            conversation_id=conversation["id"],
        )
        # “我没点”不是“按钮没出现”，不应再催一次工具
        self.assertEqual(len(self.llm.requests), 1)

    def test_similar_song_request_forces_generate_not_regenerate(self):
        prepared = SimpleNamespace(
            explicit_generation=True,
            user_text="再生成一首和《晨雾》一样的",
        )
        self.assertEqual(
            self.assistant._forced_tool_choice(prepared),
            {"type": "function", "function": {"name": "generate_music"}},
        )

    def test_next_song_continuation_forces_generation_tool_call(self):
        conversation = self.assistant.conversations.create()
        self.assistant.conversations.append_turn(
            conversation["id"], request_id="multi-1", user_text="给我设计 12 首不同风格的歌"
        )
        self.assistant.conversations.append_assistant(
            conversation["id"],
            "第 1 首已出提案，点完我就出第 2 首《Paper Lanterns》。",
            "assistant-multi-1",
        )
        self.llm.rounds = [
            {"text": "好的，第 2 首这就来。", "calls": []},
            {"text": "", "calls": [generation_call("call-next-song")]},
            {"text": "参数已就绪，请点击「开始生成」。", "calls": []},
        ]
        _, events = self.chat(
            "继续", request_id="multi-2", conversation_id=conversation["id"]
        )
        self.assertEqual(len(self._proposals(events)), 1)

    def test_explicit_generation_forces_generate_tool_on_first_round(self):
        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-forced")]},
            {"text": "参数已就绪，请点击「开始生成」。", "calls": []},
        ]
        _, events = self.chat("生成一首《夜路》", request_id="forced-choice")
        self.assertEqual(len(self._proposals(events)), 1)
        self.assertEqual(
            self.llm.requests[0]["tool_choice"],
            {"type": "function", "function": {"name": "generate_music"}},
        )
        # 后续轮次回到 auto，允许模型按工具错误修正参数
        self.assertIsNone(self.llm.requests[1]["tool_choice"])

    def test_normal_chat_does_not_force_tool_choice(self):
        self.llm.rounds = [{"text": "你好", "calls": []}]
        self.chat("你好", request_id="chat-no-force")
        self.assertIsNone(self.llm.requests[0]["tool_choice"])

    def test_fabricated_task_number_gets_correction_and_is_persisted(self):
        self.llm.rounds = [
            {"text": "任务号 abc123 已提交，状态 queued，稍后就能听。", "calls": []},
        ]
        response, events = self.chat("帮我看看这版歌词的情绪", request_id="fabricated-job")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertIn("本轮没有实际提交", deltas)
        conversation_id = response.headers["X-Conversation-Id"]
        stored = self.client.get(f"/api/assistant/conversations/{conversation_id}").json()
        self.assertIn("本轮没有实际提交", stored["messages"][-1]["content"])

    def test_history_question_is_exempt_from_correction(self):
        self.llm.rounds = [
            {"text": "上次那个任务号是 abc123，已提交。", "calls": []},
        ]
        _, events = self.chat("上次那个任务号是多少", request_id="history-question")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertNotIn("本轮没有实际提交", deltas)

    def test_alignment_queue_does_not_trigger_submission_correction(self):
        self.llm.rounds = [
            {
                "text": "《归途》的歌词已重新进入对齐队列，正在对齐排队中，是否成功以本地对齐结果为准。",
                "calls": [],
            },
        ]
        _, events = self.chat("重新计算《归途》的歌词", request_id="alignment-queue")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertNotIn("本轮没有实际提交", deltas)

    def test_task_queue_claim_still_triggers_submission_correction(self):
        self.llm.rounds = [{"text": "任务排队中，稍等就好。", "calls": []}]
        _, events = self.chat("进度怎么样了", request_id="task-queue")
        deltas = "".join(event.get("delta", "") for event in events)
        self.assertIn("本轮没有实际提交", deltas)

    def test_long_history_is_summarized_and_recent_job_state_is_injected(self):
        conversation = self.assistant.conversations.create()
        for index in range(30):
            self.assistant.conversations.append_turn(
                conversation["id"],
                request_id=f"history-{index}",
                user_text=f"第 {index} 轮：" + "我们继续讨论这首歌的编曲细节。" * 20,
            )
            self.assistant.conversations.append_assistant(
                conversation["id"],
                "助手回复：" + "主歌减配器，副歌铺满和声。" * 60,
                f"assistant-history-{index}",
                tools=[
                    {
                        "tool": "generate_music",
                        "status": "complete",
                        "detail": "任务已登记",
                        "job_id": "job-old",
                    }
                ],
            )
        job = self.jobs.create(job_body(request_id="budget-job"))
        self.llm.rounds = [{"text": "我只按真实任务状态回答。", "calls": []}]
        self.chat(
            "继续刚才那首歌的编曲", request_id="budget-turn", conversation_id=conversation["id"]
        )

        sent = self.llm.requests[0]["messages"]
        summary_notes = [
            message["content"]
            for message in sent
            if message["role"] == "system" and "较早对话摘要" in message["content"]
        ]
        self.assertEqual(len(summary_notes), 1)
        self.assertLessEqual(len(summary_notes[0]), HISTORY_SUMMARY_CHARS + 1)
        job_notes = [
            message["content"]
            for message in sent
            if message["role"] == "system" and "最近任务真实状态" in message["content"]
        ]
        self.assertEqual(len(job_notes), 1)
        self.assertIn(job.id, job_notes[0])
        self.assertIn("status=queued", job_notes[0])
        history_chars = sum(
            len(message["content"])
            for message in sent
            if message["role"] in {"user", "assistant"} or "较早对话摘要" in message["content"]
        )
        self.assertLessEqual(history_chars, MAX_HISTORY_CHARS)

    def test_follow_ups_are_streamed_after_message_complete(self):
        self.llm.rounds = [
            {
                "text": "你好，想聊点什么？",
                "calls": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        ]
        self.llm.complete_json = lambda settings, messages, max_tokens=220: {
            "content": '{"suggestions": ["帮我写一首抒情歌", "推荐一个有节奏感的风格"]}',
            "usage": {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21},
        }

        _, events = self.chat("你好")

        types = [event["type"] for event in events]
        self.assertIn("suggestions", types)
        self.assertLess(types.index("message.complete"), types.index("suggestions"))
        suggestion_event = next(event for event in events if event["type"] == "suggestions")
        self.assertEqual(
            suggestion_event["items"], ["帮我写一首抒情歌", "推荐一个有节奏感的风格"]
        )
        # 正文一轮 + 建议一轮，各记一次用量
        stats = self.assistant.usage_store.stats("all")
        self.assertEqual(stats["llm"]["calls"], 2)

    def test_follow_up_failure_does_not_emit_suggestions(self):
        self.llm.rounds = [{"text": "好的。", "calls": []}]

        def broken(settings, messages, max_tokens=220):
            raise RuntimeError("建议服务不可用")

        self.llm.complete_json = broken

        _, events = self.chat("继续")

        self.assertNotIn("suggestions", [event["type"] for event in events])
        self.assertIn("message.complete", [event["type"] for event in events])


class FollowUpParseTests(unittest.TestCase):
    def test_parses_and_cleans_suggestions(self):
        raw = '{"suggestions": ["  换一首更慢的  ", "把歌词改短一点", "换一首更慢的", "", 3]}'
        self.assertEqual(_parse_follow_ups(raw), ["换一首更慢的", "把歌词改短一点"])

    def test_limits_count_and_drops_overlong_items(self):
        long_one = "太" * (MAX_FOLLOW_UP_CHARS + 1)
        items = ["建议一", "建议二", "建议三", "建议四"]
        raw = json.dumps({"suggestions": [long_one, *items]}, ensure_ascii=False)
        self.assertEqual(_parse_follow_ups(raw), items[:MAX_FOLLOW_UPS])

    def test_invalid_payloads_return_empty_list(self):
        self.assertEqual(_parse_follow_ups(""), [])
        self.assertEqual(_parse_follow_ups("not json"), [])
        self.assertEqual(_parse_follow_ups("[]"), [])
        self.assertEqual(_parse_follow_ups('{"suggestions": "换一首"}'), [])



class GenerateToolValidationTests(unittest.TestCase):
    def test_instrumental_cot_error_shows_actual_value(self):
        # 只走到纯器乐参数校验，不需要真实的任务服务
        ctx = SimpleNamespace(explicit_generation=True, generation_job=None)
        args = {
            "title": "纯器乐练习",
            "style": "instrumental ambient",
            "lyrics": "[Intro]\n[Outro]",
            "cot": "off",
            "duration_seconds": 60,
        }
        with self.assertRaises(ToolError) as captured:
            _generate(args, ctx)
        self.assertIn("cot=off", str(captured.exception))


class LyricsAuditUnitTests(unittest.TestCase):
    def test_rebuild_preserves_markers_and_replaces_body(self):
        submitted = "[Intro]\n\n[Verse]\n旧一\n旧二\n\n[Outro]"
        source = ["新一", "新二", "新三"]
        rebuilt = _rebuild_lyrics_with_source_body(submitted, source)
        self.assertEqual(_body_lines(rebuilt), source)
        self.assertIn("[Intro]", rebuilt)
        self.assertIn("[Outro]", rebuilt)
        self.assertNotIn("旧一", rebuilt)

    def test_rebuild_appends_extra_source_lines(self):
        self.assertEqual(
            _body_lines(_rebuild_lyrics_with_source_body("[Verse]\n唯一", ["a", "b", "c"])),
            ["a", "b", "c"],
        )

    def test_body_lines_strips_markers_and_estimated_prefix(self):
        self.assertEqual(_body_lines_of("[Verse]\n【估算】第一行\n\n第二行"), ["第一行", "第二行"])

    def test_detect_source_returns_song_id_with_intent(self):
        ctx = SimpleNamespace(
            user_text="生成",
            previous_assistant_text="《归途》的歌词如下，要用的歌词已列好",
            conversation_text="用户：读取《归途》（歌曲 ID：abc123def456）的歌词来生成",
        )
        self.assertEqual(_detect_source_song_query(ctx), "abc123def456")

    def test_detect_source_returns_title_without_id(self):
        ctx = SimpleNamespace(
            user_text="开始生成，用《星海》的歌词",
            previous_assistant_text="",
            conversation_text="用《星海》的歌词生成",
        )
        self.assertEqual(_detect_source_song_query(ctx), "星海")

    def test_detect_source_none_without_source_intent(self):
        # 只是描述某歌有多少行歌词，没有“用它来生成”的意图，不应误判为来源
        ctx = SimpleNamespace(
            user_text="随便来一首",
            previous_assistant_text="《归途》有八行歌词",
            conversation_text="《归途》歌词",
        )
        self.assertIsNone(_detect_source_song_query(ctx))

    def test_detect_source_ignores_negative_or_correction(self):
        for text in (
            "不要用上次《月光下的温柔》的歌词，这次写全新的",
            "《月光下的温柔》的歌词不对，改成新的",
        ):
            ctx = SimpleNamespace(
                user_text=text,
                previous_assistant_text="《月光下的温柔》的歌词如下",
                conversation_text=text,
            )
            self.assertIsNone(_detect_source_song_query(ctx), text)

    def test_reply_consistency_flags_stale_tool_lyrics(self):
        reply = (
            "**歌名：温暖时光**\n\n[Intro]\n阳光洒在窗台\n温暖缓缓入心怀\n\n"
            "[Verse1]\n全新的第一句\n全新的第二句"
        )
        lyrics = (
            "[Intro]\n月光轻轻洒在窗前\n温暖时光慢慢流淌\n\n"
            "[Verse1]\n旧的第一句\n旧的第二句"
        )
        issues = _reply_consistency_issues(lyrics, "温暖时光", reply)
        self.assertTrue(issues)
        self.assertTrue(any("歌词" in issue for issue in issues))

    def test_reply_consistency_accepts_matching_lyrics(self):
        lyrics = "[Intro]\n相同的开场白\n相同的第二行\n\n[Chorus]\n相同的副歌一\n相同的副歌二"
        reply = f"**歌名：温暖时光**\n\n{lyrics}"
        self.assertEqual(_reply_consistency_issues(lyrics, "温暖时光", reply), [])

    def test_reply_consistency_accepts_meta_note_after_title(self):
        lyrics = "[Intro]\n相同的开场白\n相同的第二行"
        reply = f"《夜行（新版会自动编号，原版保持不变）》已准备好。\n\n{lyrics}"
        self.assertEqual(_reply_consistency_issues(lyrics, "夜行", reply), [])

    def test_reply_consistency_flags_title_mismatch(self):
        lyrics = "[Intro]\n相同的开场白\n相同的第二行"
        reply = f"**歌名：心灵港湾**\n\n{lyrics}"
        issues = _reply_consistency_issues(lyrics, "温暖时光", reply)
        self.assertTrue(any("歌名" in issue for issue in issues))

    def test_generate_blocks_when_tool_lyrics_differ_from_reply(self):
        reply = (
            "**歌名：温暖时光**\n\n[Intro]\n阳光洒在窗台\n温暖缓缓入心怀\n\n"
            "[Verse1]\n全新的第一句\n全新的第二句"
        )
        args = {
            "title": "温暖时光",
            "style": "pop, 90 BPM",
            "lyrics": "[Intro]\n月光轻轻洒在窗前\n温暖时光慢慢流淌\n\n[Verse1]\n旧的第一句\n旧的第二句",
            "cot": "full",
        }
        ctx = SimpleNamespace(
            current_assistant_text=reply,
            generation_request_id="req-consistency",
            user_text="新写一首",
            previous_assistant_text=None,
            conversation_text="",
        )
        with self.assertRaises(ToolError) as caught:
            _generate(args, ctx)
        self.assertIn("一致性检查", str(caught.exception))

    def test_audit_no_source_keeps_lyrics_unchanged(self):
        ctx = SimpleNamespace(user_text="", previous_assistant_text=None, conversation_text="")
        audit, final = _audit_lyrics_payload({}, ctx, "[Verse]\n原词")
        self.assertFalse(audit["checked"])
        self.assertEqual(final, "[Verse]\n原词")
        self.assertIn("未识别到", audit["note"])


class FakeResponse:
    def __init__(self, lines, content_type="text/event-stream"):
        self.lines = lines
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def __iter__(self):
        return iter(self.lines)


class FakeOpener:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return self.response


class OpenAIStreamingTests(unittest.TestCase):
    def test_text_and_fragmented_tool_call_are_reassembled_without_network(self):
        chunks = [
            {"choices": [{"delta": {"content": "好的"}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call-1",
                                    "function": {"name": "generate_music", "arguments": '{"title":"夜'},
                                }
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": '路","style":"dream pop"}'}}
                            ]
                        }
                    }
                ]
            },
        ]
        lines = [f"data: {json.dumps(chunk, ensure_ascii=False)}\n".encode() for chunk in chunks]
        lines.append(b"data: [DONE]\n\n")
        opener = FakeOpener(FakeResponse(lines))
        client = OpenAICompatibleClient(opener=opener, sleep=lambda _: None)
        settings = LlmSettings(base_url="https://llm.invalid/v1", model="mock", api_key="mock")
        result = list(client.stream(settings, [], []))
        self.assertEqual(result[0], {"type": "text", "text": "好的"})
        done = result[-1]
        self.assertEqual(done["content"], "好的")
        self.assertEqual(done["tool_calls"][0]["id"], "call-1")
        self.assertEqual(done["tool_calls"][0]["name"], "generate_music")
        self.assertEqual(json.loads(done["tool_calls"][0]["arguments"]), {"title": "夜路", "style": "dream pop"})
        self.assertEqual(len(opener.requests), 1)

    def test_usage_only_final_chunk_is_captured(self):
        chunks = [
            {"choices": [{"delta": {"content": "hi"}}]},
            {
                "choices": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        ]
        lines = [f"data: {json.dumps(chunk)}\n".encode() for chunk in chunks]
        lines.append(b"data: [DONE]\n\n")
        opener = FakeOpener(FakeResponse(lines))
        client = OpenAICompatibleClient(opener=opener, sleep=lambda _: None)
        settings = LlmSettings(base_url="https://llm.invalid/v1", model="mock", api_key="mock")
        result = list(client.stream(settings, [], []))
        self.assertEqual(
            result[-1]["usage"],
            {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        )

    def test_stream_options_retried_without_field_on_400(self):
        lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', b"data: [DONE]\n\n"]

        class Opener:
            def __init__(self):
                self.requests = []

            def open(self, request, timeout):
                self.requests.append(request)
                if len(self.requests) == 1:
                    raise urllib.error.HTTPError(
                        request.full_url,
                        400,
                        "Bad Request",
                        None,
                        io.BytesIO(b'{"detail":"unknown field stream_options"}'),
                    )
                return FakeResponse(lines)

        opener = Opener()
        client = OpenAICompatibleClient(opener=opener, sleep=lambda _: None)
        settings = LlmSettings(base_url="https://llm.invalid/v1", model="mock", api_key="mock")
        result = list(client.stream(settings, [], []))
        self.assertEqual(result[-1]["content"], "hi")
        first = json.loads(opener.requests[0].data)
        second = json.loads(opener.requests[1].data)
        self.assertIn("stream_options", first)
        self.assertNotIn("stream_options", second)
        self.assertEqual(len(opener.requests), 2)

    def test_max_tokens_retried_without_field_on_400(self):
        lines = [b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n', b"data: [DONE]\n\n"]

        class Opener:
            def __init__(self):
                self.requests = []

            def open(self, request, timeout):
                self.requests.append(request)
                if len(self.requests) == 1:
                    raise urllib.error.HTTPError(
                        request.full_url,
                        400,
                        "Bad Request",
                        None,
                        io.BytesIO(b'{"detail":"unsupported parameter max_tokens"}'),
                    )
                return FakeResponse(lines)

        opener = Opener()
        client = OpenAICompatibleClient(opener=opener, sleep=lambda _: None)
        settings = LlmSettings(base_url="https://llm.invalid/v1", model="mock", api_key="mock")
        result = list(client.stream(settings, [], []))
        self.assertEqual(result[-1]["content"], "hi")
        first = json.loads(opener.requests[0].data)
        second = json.loads(opener.requests[1].data)
        self.assertEqual(first["max_tokens"], 1600)
        self.assertNotIn("max_tokens", second)
        self.assertEqual(len(opener.requests), 2)


class ProposalHistoryTests(unittest.TestCase):
    @staticmethod
    def _messages(*, submitted: bool = False, follow_up: str = "副歌再多一点，继续改") -> list[dict]:
        tool = {
            "tool": "generate_music",
            "status": "complete",
            "proposal": {
                "type": "generate",
                "params": {
                    "title": "夜路",
                    "style": "dream pop",
                    "lyrics": "[Verse]\n第一句\n[Chorus]\n第二句",
                    "duration_seconds": 300,
                },
            },
        }
        if submitted:
            tool["job_id"] = "job-1"
        return [
            {"role": "user", "content": "来一首《夜路》"},
            {"role": "assistant", "content": "提案好了", "tools": [tool]},
            {"role": "user", "content": follow_up},
        ]

    def test_history_injects_last_unsubmitted_proposal(self) -> None:
        history = AssistantService._budgeted_history(
            self._messages(), 2
        )
        joined = "\n".join(item["content"] for item in history)
        self.assertIn("上一版未提交提案", joined)
        self.assertIn("夜路", joined)
        self.assertIn("[Verse]", joined)

    def test_history_skips_submitted_proposal(self) -> None:
        history = AssistantService._budgeted_history(
            self._messages(submitted=True), 2
        )
        joined = "\n".join(item["content"] for item in history)
        self.assertNotIn("上一版未提交提案", joined)

    def test_history_skips_without_proposal_reference(self) -> None:
        history = AssistantService._budgeted_history(
            self._messages(follow_up="来一首完全不同主题的新歌"), 2
        )
        joined = "\n".join(item["content"] for item in history)
        self.assertNotIn("上一版未提交提案", joined)

    def test_history_injects_recent_tool_facts(self) -> None:
        # 模型需要看到“上一轮到底调没调工具”，不能只留下自己的文字叙述
        history = AssistantService._budgeted_history(self._messages(), 2)
        joined = "\n".join(item["content"] for item in history)
        self.assertIn("最近工具执行事实", joined)
        self.assertIn("generate_music", joined)
        self.assertIn("只生成提案，未提交", joined)

    def test_tool_facts_show_submitted_job(self) -> None:
        history = AssistantService._budgeted_history(
            self._messages(submitted=True), 2
        )
        joined = "\n".join(item["content"] for item in history)
        self.assertIn("job_id=job-1", joined)
        self.assertNotIn("只生成提案，未提交", joined)


if __name__ == "__main__":
    unittest.main()
