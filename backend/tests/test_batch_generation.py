import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.assistant_service import AssistantService
from app.job_service import GenerationJobService
from app.library import SongLibrary
from app.main import create_app
from app.settings_store import SettingsStore, SettingsUpdate
from test_jobs import FakeClient


def generation_proposal(**changes) -> dict:
    params = {
        "title": "夜路",
        "style": "dream pop, soft female vocal, Mandarin, 84 bpm",
        "lyrics": "[Verse]\n路灯陪着晚归的人\n\n[Chorus]\n别关掉回家的灯",
        "duration_seconds": 300,
        "cot": "full",
        "steps": 32,
        "cfg": 1.0,
        "seed": 42,
        "abc": "",
        "lm_seed": 42,
    }
    params.update(changes)
    return {
        "type": "generate",
        "params": params,
        "summary": {"title": params["title"]},
        "audit": {},
    }


class BatchGenerationTests(unittest.TestCase):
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
        self.assistant = AssistantService(
            self.data_dir,
            self.settings,
            self.jobs,
            self.library,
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
        self.jobs.close()
        self.temporary_directory.cleanup()

    def submit_batch(self, items, batch_id="batch-test-0001"):
        response = self.client.post(
            "/api/generation/batches",
            json={"batch_id": batch_id, "items": items},
        )
        return response

    def test_batch_creates_queued_jobs_with_batch_fields(self):
        items = [
            {"proposal": generation_proposal(title=f"批量歌曲 {index}")}
            for index in range(3)
        ]
        response = self.submit_batch(items)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["batch_id"], "batch-test-0001")
        jobs = self.jobs.list()
        self.assertEqual(len(jobs), 3)
        self.assertTrue(all(job.status == "queued" for job in jobs))
        self.assertEqual({job.batch_id for job in jobs}, {"batch-test-0001"})
        self.assertEqual({job.batch_size for job in jobs}, {3})
        indexed = sorted(jobs, key=lambda job: job.batch_index)
        self.assertEqual([job.batch_index for job in indexed], [0, 1, 2])
        self.assertEqual([job.request.title for job in indexed], ["批量歌曲 0", "批量歌曲 1", "批量歌曲 2"])
        self.assertEqual(len(body["items"]), 3)

    def test_batch_is_idempotent_by_batch_id(self):
        items = [{"proposal": generation_proposal(title="只生成一次")}]
        first = self.submit_batch(items)
        second = self.submit_batch(items)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(
            first.json()["items"][0]["job"]["id"],
            second.json()["items"][0]["job"]["id"],
        )

    def test_batch_invalid_item_creates_nothing(self):
        items = [
            {"proposal": generation_proposal(title="合法歌曲")},
            {"proposal": generation_proposal(title="非法歌曲", steps=2)},
        ]
        response = self.submit_batch(items)

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("第 2 首", response.json()["detail"])
        self.assertEqual(self.jobs.list(), [])

    def test_batch_duplicate_tool_call_does_not_duplicate_job(self):
        proposal = generation_proposal(title="重复点击")
        items = [
            {"proposal": proposal, "conversation_id": "conv-1", "tool_call_id": "call-1"},
            {"proposal": proposal, "conversation_id": "conv-1", "tool_call_id": "call-1"},
        ]
        response = self.submit_batch(items)

        self.assertEqual(response.status_code, 200, response.text)
        jobs = self.jobs.list()
        self.assertEqual(len(jobs), 1)
        job_ids = {item["job"]["id"] for item in response.json()["items"]}
        self.assertEqual(job_ids, {jobs[0].id})

    def test_batch_cancel_pending_only_cancels_queued(self):
        items = [
            {"proposal": generation_proposal(title=f"取消测试 {index}")}
            for index in range(3)
        ]
        response = self.submit_batch(items)
        self.assertEqual(response.status_code, 200, response.text)
        jobs = sorted(self.jobs.list(), key=lambda job: job.batch_index)
        # 模拟首项已被 worker 取走执行，取消批次不应影响运行中的任务
        with self.jobs._condition:
            self.jobs._jobs[jobs[0].id].status = "running"
            self.jobs._save_locked()

        cancel = self.client.post(
            "/api/generation/batches/batch-test-0001/cancel", json={}
        )
        self.assertEqual(cancel.status_code, 200, cancel.text)
        statuses = {job.id: job.status for job in self.jobs.list()}
        self.assertEqual(statuses[jobs[0].id], "running")
        self.assertEqual(statuses[jobs[1].id], "cancelled")
        self.assertEqual(statuses[jobs[2].id], "cancelled")


if __name__ == "__main__":
    unittest.main()
