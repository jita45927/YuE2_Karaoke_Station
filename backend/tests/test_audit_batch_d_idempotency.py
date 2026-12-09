"""审计批次 D4：助手生成提案保留 request_id，重复提交只登记一个任务。"""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.assistant_service import AssistantChatRequest, AssistantService
from app.job_service import GenerationJobService
from app.library import SongLibrary
from app.settings_store import SettingsStore, SettingsUpdate
from test_jobs import FakeClient


def generation_call(call_id="call-generate", title="夜路", **changes):
    arguments = {
        "title": title,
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


class FakeLlm:
    def __init__(self, rounds=None):
        self.rounds = list(rounds or [])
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
        }


class ProposalIdempotencyTests(unittest.TestCase):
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
        self.jobs = GenerationJobService(
            self.data_dir,
            self.settings,
            FakeClient(),
            poll_interval=0,
        )
        self.library = SongLibrary(self.data_dir, self.jobs)
        self.llm = FakeLlm()
        self.assistant = AssistantService(
            self.data_dir,
            self.settings,
            self.jobs,
            self.library,
            self.llm,
        )

    def tearDown(self):
        self.jobs.close()
        self.temporary_directory.cleanup()

    def propose(self, request_id="turn-1", title="夜路"):
        """走一轮助手对话，拿到真实持久化的提案与工具调用 ID。"""
        self.llm.rounds = [
            {"text": "", "calls": [generation_call("call-gen", title=title)]},
            {"text": "参数已就绪，请点击「开始生成」。", "calls": []},
        ]
        prepared = self.assistant.prepare(
            AssistantChatRequest(message="来一版", request_id=request_id)
        )
        events = list(self.assistant.stream(prepared))
        complete = [event for event in events if event["type"] == "tool.complete"]
        self.assertEqual(len(complete), 1, events)
        proposal = complete[0]["output"]["proposal"]
        self.assertIsNotNone(proposal)
        return prepared.conversation_id, complete[0]["tool_call_id"], proposal

    def test_same_proposal_submitted_twice_creates_one_job(self):
        conversation_id, tool_call_id, proposal = self.propose("turn-1")

        first = self.assistant.submit_generation_proposal(
            proposal, conversation_id=conversation_id, tool_call_id=tool_call_id
        )
        second = self.assistant.submit_generation_proposal(
            proposal, conversation_id=conversation_id, tool_call_id=tool_call_id
        )

        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.song_id, second.song_id)
        self.assertEqual(second.request_id, first.request_id)

    def test_proposal_persists_request_id(self):
        conversation_id, _, proposal = self.propose("turn-1")
        self.assertIsInstance(proposal["params"].get("request_id"), str)
        self.assertTrue(proposal["params"]["request_id"])

        stored = self.assistant.conversations.get(conversation_id)
        stored_tool = stored["messages"][-1]["tools"][0]
        self.assertIn("request_id", stored_tool["proposal"]["params"])
        self.assertEqual(
            stored_tool["proposal"]["params"]["request_id"],
            proposal["params"]["request_id"],
        )

    def test_legacy_proposal_without_request_id_is_still_idempotent(self):
        _, _, proposal = self.propose("turn-1")
        legacy = copy.deepcopy(proposal)
        legacy["params"].pop("request_id", None)

        # 旧提案没有 request_id，也不带会话上下文：派生稳定键后仍只登记一个任务
        first = self.assistant.submit_generation_proposal(legacy)
        second = self.assistant.submit_generation_proposal(legacy)

        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(first.id, second.id)
        self.assertEqual(second.request_id, first.request_id)

    def test_distinct_proposals_create_two_jobs(self):
        _, _, first_proposal = self.propose("turn-a", title="夜路")
        _, _, second_proposal = self.propose("turn-b", title="星痕")

        first = self.assistant.submit_generation_proposal(first_proposal)
        second = self.assistant.submit_generation_proposal(second_proposal)

        self.assertEqual(len(self.jobs.list()), 2)
        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.request_id, second.request_id)


if __name__ == "__main__":
    unittest.main()
