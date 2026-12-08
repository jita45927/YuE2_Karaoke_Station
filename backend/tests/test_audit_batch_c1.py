"""审计批次 C1–C3 回归：取消竞态、总超时、落盘回滚、提交回收、引擎残留。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_jobs import FakeClient, job_body  # noqa: E402

from app.job_service import (  # noqa: E402
    JobConflictError,
    GenerationJobService,
)
from app.settings_store import SettingsStore  # noqa: E402
from app.yue2_engine import Yue2Engine  # noqa: E402


class CancelAwareClient(FakeClient):
    """可在 cancel 网络调用期间触发“worker 已完成”的回调。"""

    def __init__(self) -> None:
        super().__init__()
        self.on_cancel = None

    def cancel(self, task_id):
        self.cancel_calls += 1
        if self.on_cancel is not None:
            self.on_cancel(task_id)
        return self.cancel_result


class FakeProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode

    def poll(self):
        return self.returncode


class BatchC1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.fake = CancelAwareClient()
        self.service = GenerationJobService(
            self.data_dir, self.settings, self.fake, poll_interval=0
        )

    def tearDown(self) -> None:
        self.service.close()
        self.temporary_directory.cleanup()

    def _running_job(self):
        job = self.service.create(job_body())
        self.service.run_once()  # 提交
        running = self.service.get(job.id)
        self.assertEqual(running.status, "running")
        return running

    def test_cancel_does_not_override_succeeded(self) -> None:
        job = self._running_job()

        def finish_during_cancel(_task_id: str) -> None:
            self.service._set_status(
                job.id, expected="running", status="succeeded", status_message="完成"
            )

        self.fake.on_cancel = finish_during_cancel
        with self.assertRaises(JobConflictError) as caught:
            self.service.cancel(job.id)
        self.assertIn("已结束", str(caught.exception))
        self.assertEqual(self.service.get(job.id).status, "succeeded")

    def test_running_job_times_out_when_status_never_changes(self) -> None:
        job = self.service.create(job_body())
        with patch("app.job_service.MAX_RUNNING_SECONDS", 0):
            self.service.run_once()  # 提交，进入 running
            self.service._jobs[job.id].updated_at = "2000-01-01T00:00:00Z"
            self.service.run_once()  # 轮询前触发总超时
        failed = self.service.get(job.id)
        self.assertEqual(failed.status, "failed")
        self.assertIn("超时", failed.status_message or "")
        self.assertEqual(self.fake.query_calls, 0)

    def test_set_status_rolls_back_memory_when_save_fails(self) -> None:
        job = self.service.create(job_body())
        before = self.service._jobs[job.id]
        status_before, updated_before = before.status, before.updated_at
        with patch.object(self.service, "_save_locked", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.service._set_status(job.id, status="failed", status_message="x")
        after = self.service._jobs[job.id]
        self.assertEqual(after.status, status_before)
        self.assertEqual(after.updated_at, updated_before)

    def test_stale_submitting_is_recovered_and_not_resubmitted(self) -> None:
        job = self.service.create(job_body())
        self.service._set_status(job.id, expected="queued", status="submitting")
        with patch("app.job_service.SUBMITTING_TIMEOUT", 0):
            self.service._jobs[job.id].updated_at = "2000-01-01T00:00:00Z"
            self.service.run_once()
        recovered = self.service.get(job.id)
        self.assertEqual(recovered.status, "unknown")
        self.assertIn("提交超时", recovered.status_message or "")
        self.assertEqual(self.fake.submit_calls, 0)


class BatchC3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.engine = Yue2Engine(
            self.root / "models",
            base_url="http://127.0.0.1:18087",
            log_path=self.root / "engine.log",
        )

    def tearDown(self) -> None:
        self.engine.close()
        self.temporary_directory.cleanup()

    def test_exited_process_is_cleared_and_probed(self) -> None:
        self.engine._log_handle = (self.root / "engine.log").open("ab")
        handle = self.engine._log_handle
        self.engine._process = FakeProcess(0)

        with patch.object(self.engine, "_call", return_value={}) as call:
            available = self.engine.is_available()

        self.assertTrue(available)
        call.assert_called_once()
        self.assertIsNone(self.engine._process)
        self.assertIsNone(self.engine._log_handle)
        self.assertTrue(handle.closed)
        self.assertTrue((self.root / "engine.log").exists())


if __name__ == "__main__":
    unittest.main()
