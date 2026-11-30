import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.job_service import GenerationJobService
from app.models import CreateGenerationJobRequest
from app.runninghub_client import RunningHubError, UnknownSubmissionError
from app.settings_store import SettingsStore

MP3_FRAME = b"\xff\xfb\x90\x00" + bytes(413)


def job_body(**changes) -> CreateGenerationJobRequest:
    values = {
        "title": "my: song?",
        "style": "synth pop",
        "lyrics": "line one\nline two",
        "duration_seconds": 30,
        "cot": "full",
        "steps": 30,
        "cfg": 4.5,
        "seed": 99,
        "request_id": "request-1",
    }
    values.update(changes)
    return CreateGenerationJobRequest(**values)


class FakeClient:
    def __init__(self):
        self.submit_calls = 0
        self.query_calls = 0
        self.cancel_calls = 0
        self.cancel_result = {"ok": True}
        self.submit_error = None
        self.queries = []
        self.audio = MP3_FRAME

    def submit(self, request):
        self.submit_calls += 1
        if self.submit_error:
            raise self.submit_error
        return {"task_id": "rh-task", "status": "RUNNING"}

    def query(self, task_id):
        self.query_calls += 1
        result = self.queries.pop(0) if self.queries else {"status": "RUNNING"}
        if isinstance(result, Exception):
            raise result
        return result

    def download(self, url):
        return self.audio

    def cancel(self, task_id):
        self.cancel_calls += 1
        return self.cancel_result


class JobServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.fake = FakeClient()
        self.service = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)

    def tearDown(self):
        self.service.close()
        self.temporary_directory.cleanup()

    def test_explicit_create_is_idempotent_and_persistent(self):
        job = self.service.create(job_body())
        duplicate = self.service.create(job_body(title="ignored"))
        self.assertEqual(duplicate.id, job.id)
        self.assertEqual(self.fake.submit_calls, 0)
        saved = json.loads((self.data_dir / "jobs.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["jobs"][0]["provider_task_id"], None)
        self.assertNotIn("api_key", json.dumps(saved))

        restarted = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)
        self.assertEqual(restarted.get(job.id).status, "queued")
        restarted.close()

    def test_unknown_submission_is_never_retried(self):
        self.fake.submit_error = UnknownSubmissionError("timeout")
        job = self.service.create(job_body())
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "unknown")
        self.service.run_once()
        restarted = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)
        restarted.run_once()
        self.assertEqual(restarted.get(job.id).status, "unknown")
        self.assertEqual(self.fake.submit_calls, 1)
        restarted.close()

    def test_submitting_recovers_as_unknown_and_running_resumes_query(self):
        unknown = self.service.create(job_body(request_id="unknown"))
        self.service._set_status(unknown.id, status="submitting")
        running = self.service.create(job_body(request_id="running"))
        self.service._set_status(running.id, status="running", provider_task_id="rh-existing")
        self.fake.queries.append({"status": "RUNNING"})

        restarted = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)
        self.assertEqual(restarted.get(unknown.id).status, "unknown")
        self.assertEqual(restarted.get(running.id).status, "running")
        restarted.run_once()
        self.assertEqual(self.fake.submit_calls, 0)
        self.assertEqual(self.fake.query_calls, 1)
        restarted.close()

    def test_polling_success_downloads_node_41_and_archives(self):
        self.fake.queries.append(
            {
                "status": "SUCCESS",
                "results": [
                    {"nodeId": "40", "url": "https://cdn.myqcloud.com/wrong.mp3"},
                    {"nodeId": "41", "url": "https://cdn.myqcloud.com/right.mp3"},
                ],
            }
        )
        job = self.service.create(job_body())
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "running")
        self.service.run_once()
        completed = self.service.get(job.id)
        self.assertEqual(completed.status, "succeeded")
        target = self.data_dir / "music" / job.song_id
        self.assertEqual((target / "my song.mp3").read_bytes(), MP3_FRAME)
        self.assertEqual((target / "lyrics.txt").read_text(encoding="utf-8"), "line one\nline two")
        request = json.loads((target / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request["output_format"], "mp3")
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["lyrics_status"], "pending")
        self.assertAlmostEqual(manifest["duration_seconds"], 1152 / 44100, places=5)
        self.assertFalse(list(target.glob("*.tmp")))

    def test_polling_failure_and_transient_query_retry(self):
        job = self.service.create(job_body())
        self.service.run_once()
        self.fake.queries.extend([RunningHubError("temporary"), {"status": "FAILED", "error": "bad input"}])
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "running")
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "failed")
        self.assertEqual(self.service.get(job.id).error, "bad input")
        self.assertEqual(self.fake.submit_calls, 1)

    def test_cloud_cancel_rejection_keeps_job_running(self):
        job = self.service.create(job_body())
        self.service.run_once()
        self.fake.cancel_result = {"ok": False}

        with self.assertRaisesRegex(RunningHubError, "云端拒绝取消"):
            self.service.cancel(job.id)

        self.assertEqual(self.fake.cancel_calls, 1)
        self.assertEqual(self.service.get(job.id).status, "running")

    def test_atomic_job_save_preserves_previous_records(self):
        job = self.service.create(job_body())
        original = (self.data_dir / "jobs.json").read_bytes()
        with patch("app.job_service.os.replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                self.service._set_status(job.id, status="failed")
        self.assertEqual((self.data_dir / "jobs.json").read_bytes(), original)
        self.assertFalse(list(self.data_dir.glob("*.tmp")))

    def test_atomic_archive_failure_does_not_publish_manifest(self):
        job = self.service.create(job_body())
        self.service.run_once()
        running = self.service.get(job.id)
        real_replace = __import__("os").replace

        def fail_manifest(source, target):
            if Path(target).name == "manifest.json":
                raise OSError("simulated")
            return real_replace(source, target)

        with patch("app.archive.os.replace", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                self.service.archive.store(running, MP3_FRAME)
        target = self.data_dir / "music" / job.song_id
        self.assertFalse((target / "manifest.json").exists())
        self.assertFalse(list(target.glob("*.tmp")))


if __name__ == "__main__":
    unittest.main()
