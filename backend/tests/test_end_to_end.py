import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.alignment_service import LyricsAlignmentService
from app.assistant_service import AssistantService
from app.job_service import GenerationJobService
from app.library import SongLibrary
from app.main import create_app
from app.runninghub_client import RunningHubError, UnknownSubmissionError
from app.settings_store import SettingsStore, SettingsUpdate
from test_assistant import FakeLlm, generation_call, sse_events, tool_call
from test_jobs import FakeClient, MP3_FRAME, job_body


class MockGenerationEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.settings.update(
            SettingsUpdate(
                runninghub_api_key="mock-runninghub-key",
                llm_base_url="https://llm.invalid/v1",
                llm_model="mock-music-model",
                llm_api_key="mock-llm-key",
            )
        )
        self.runninghub = FakeClient()
        self.jobs = GenerationJobService(
            self.data_dir,
            self.settings,
            self.runninghub,
            poll_interval=0,
        )
        self.alignment = LyricsAlignmentService(
            self.data_dir,
            runner=self.mock_aligner,
        )
        self.library = SongLibrary(self.data_dir, self.jobs)
        self.llm = FakeLlm([])
        self.assistant = AssistantService(
            self.data_dir,
            self.settings,
            self.jobs,
            self.library,
            self.llm,
        )
        self.client = TestClient(
            create_app(
                self.settings,
                data_dir=self.data_dir,
                job_service=self.jobs,
                alignment_service=self.alignment,
                assistant_service=self.assistant,
            )
        )

    def tearDown(self):
        self.client.close()
        self.alignment.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    @staticmethod
    def mock_aligner(*_args, **_kwargs):
        return {
            "backend": {
                "separation": "demucs",
                "alignment": "faster_whisper_dp",
                "device": "cpu",
                "compute_type": "int8",
            },
            "stats": {
                "lyric_chars": 2,
                "asr_chars": 2,
                "matched": 2,
                "coverage": 1.0,
                "vocal_activity": [0.5, 5.0],
                "low_confidence_lines": [],
            },
            "words": [
                {"line": 0, "start": 1.0, "end": 1.4, "word": "路", "confidence": 0.95},
                {"line": 1, "start": 3.0, "end": 3.4, "word": "别", "confidence": 0.95},
            ],
        }

    def chat(self, message, request_id):
        response = self.client.post(
            "/api/assistant/chat",
            json={"message": message, "request_id": request_id},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response, sse_events(response)

    def test_full_mock_flow_and_transient_failure_recovery(self):
        self.llm.rounds = [
            {"text": "先讨论，不提交。", "calls": [generation_call()]},
            {"text": "本轮没有生成。", "calls": []},
        ]
        self.chat("讨论如何生成民谣，先不要开始", "discussion")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.runninghub.submit_calls, 0)

        self.llm.rounds = [
            {
                "text": "开始登记一次。",
                "calls": [
                    generation_call("generate-a"),
                    generation_call("generate-b", title="不应重复"),
                ],
            },
            {"text": "已登记，等待云端结果。", "calls": []},
        ]
        _, generated_events = self.chat("开始生成一首《夜路》", "generate-once")
        # 助手只出提案、不登记；点击「开始生成」后才建任务
        self.assertEqual(len(self.jobs.list()), 0)
        proposals = [
            event["output"]["proposal"]
            for event in generated_events
            if event["type"] == "tool.complete"
            and isinstance(event.get("output"), dict)
            and isinstance(event["output"].get("proposal"), dict)
        ]
        self.assertEqual(len(proposals), 2)
        submit = self.client.post("/api/assistant/generate", json={"proposal": proposals[0]})
        self.assertEqual(submit.status_code, 200, submit.text)
        self.assertEqual(len(self.jobs.list()), 1)
        job = self.jobs.list()[0]
        self.assertEqual(
            len([event for event in generated_events if event["type"] == "generation.updated"]),
            0,
        )
        songs = self.client.get("/api/songs").json()
        self.assertEqual(songs[0]["status"], "generating")

        self.jobs.run_once()
        self.assertEqual(self.runninghub.submit_calls, 1)
        self.assertEqual(self.jobs.get(job.id).status, "running")
        self.runninghub.queries.extend(
            [
                RunningHubError("模拟暂时网络失败"),
                {
                    "status": "SUCCESS",
                    "results": [
                        {"nodeId": "40", "url": "https://cdn.myqcloud.com/wrong.mp3"},
                        {"nodeId": "41", "url": "https://cdn.myqcloud.com/right.mp3"},
                    ],
                },
            ]
        )
        self.jobs.run_once()
        self.assertEqual(self.jobs.get(job.id).status, "running")
        self.assertIn("自动重试", self.jobs.get(job.id).status_message)
        self.jobs.run_once()
        self.assertEqual(self.jobs.get(job.id).status, "succeeded")
        self.assertEqual(self.runninghub.submit_calls, 1)

        target = self.data_dir / "music" / job.song_id
        self.assertEqual((target / "夜路.mp3").read_bytes(), MP3_FRAME)
        self.assertTrue((target / "lyrics.txt").is_file())
        self.assertTrue((target / "request.json").is_file())
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["lyrics_status"], "pending")
        self.assertIn(job.song_id, self.alignment._queued)
        self.assertEqual(self.client.get(f"/api/songs/{job.song_id}/lyrics").status_code, 404)

        audio = self.client.get(
            f"/api/songs/{job.song_id}/audio",
            headers={"Range": "bytes=0-9"},
        )
        self.assertEqual(audio.status_code, 206)
        self.assertEqual(audio.content, MP3_FRAME[:10])
        self.assertEqual(audio.headers["content-range"], f"bytes 0-9/{len(MP3_FRAME)}")

        self.llm.rounds = [
            {"text": "", "calls": [tool_call("play_song", {"song": "最新一首"}, "play-latest")]},
            {"text": "已发送播放事件。", "calls": []},
        ]
        _, play_events = self.chat("播放最新一首", "play-latest")
        playback = next(event for event in play_events if event["type"] == "playback")
        self.assertEqual(playback["event"], {"type": "play", "song_id": job.song_id})

        self.assertTrue(self.alignment.run_once())
        state = self.client.get(f"/api/songs/{job.song_id}/lyrics/state")
        self.assertEqual(state.status_code, 200)
        self.assertEqual(state.json()["status"], "ready")
        self.assertEqual(state.json()["backend"]["compute_type"], "int8")
        self.assertEqual(len(state.json()["lines"]), 2)
        lrc = self.client.get(f"/api/songs/{job.song_id}/lyrics")
        self.assertEqual(lrc.status_code, 200)
        self.assertIn("[00:01.00]路灯陪着晚归的人", lrc.text)
        self.assertIn("[00:03.00]别关掉回家的灯", lrc.text)
        ready_song = self.client.get(f"/api/songs/{job.song_id}").json()
        self.assertEqual(ready_song["status"], "ready")
        self.assertIsNotNone(ready_song["lyrics_url"])

        public_settings = self.client.get("/api/settings")
        self.assertTrue(public_settings.json()["has_runninghub_key"])
        self.assertTrue(public_settings.json()["has_llm_key"])
        self.assertNotIn("mock-runninghub-key", public_settings.text)
        self.assertNotIn("mock-llm-key", public_settings.text)

    def test_unknown_submission_restart_never_resubmits(self):
        self.runninghub.submit_error = UnknownSubmissionError("模拟提交结果未知")
        response = self.client.post(
            "/api/generation/jobs",
            json=job_body(request_id="unknown-e2e").model_dump(mode="json"),
        )
        self.assertEqual(response.status_code, 200)
        job_id = response.json()["id"]
        self.jobs.run_once()
        self.assertEqual(self.jobs.get(job_id).status, "unknown")
        self.assertEqual(self.runninghub.submit_calls, 1)
        song = self.client.get(f"/api/songs/{self.jobs.get(job_id).song_id}").json()
        self.assertEqual(song["status"], "unknown")
        self.assertIn("提交结果未知", song["error"])

        restarted = GenerationJobService(
            self.data_dir,
            self.settings,
            self.runninghub,
            poll_interval=0,
        )
        try:
            self.assertEqual(restarted.get(job_id).status, "unknown")
            self.assertFalse(restarted.run_once())
            self.assertEqual(self.runninghub.submit_calls, 1)
        finally:
            restarted.close()


if __name__ == "__main__":
    unittest.main()
