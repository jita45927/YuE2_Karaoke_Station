import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.job_service import (
    MAX_QUERY_RETRIES,
    GenerationJobService,
    JobConflictError,
    JobNotFoundError,
    parse_local_progress,
)
from app.assistant_tools import duration_cap
from app.gpu import GpuProbe
from app.models import CreateGenerationJobRequest
from app.runninghub_client import RunningHubError, UnknownSubmissionError
from app.settings_store import SettingsStore, SettingsUpdate
from app.usage_store import UsageStore
from app.yue2_engine import LocalEngineUnavailable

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
        self.on_submit = None
        self.on_download = None

    def submit(self, request):
        self.submit_calls += 1
        if self.on_submit is not None:
            self.on_submit(request)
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
        if self.on_download is not None:
            self.on_download(url)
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

    def test_regenerate_reuses_request_with_new_seed(self):
        job = self.service.create(job_body(seed=99, lm_seed=99))
        regenerated = self.service.regenerate(job.song_id)
        self.assertNotEqual(regenerated.id, job.id)
        self.assertNotEqual(regenerated.song_id, job.song_id)
        self.assertNotEqual(regenerated.request.seed, 99)
        self.assertNotEqual(regenerated.request.lm_seed, 99)
        for field in ("style", "lyrics", "duration_seconds", "cot", "steps", "cfg", "abc"):
            self.assertEqual(
                getattr(regenerated.request, field), getattr(job.request, field), field
            )
        self.assertEqual(regenerated.request.title, "my: song? (2)")
        self.assertIsNone(regenerated.request_id)
        self.assertEqual(self.fake.submit_calls, 0)

    def test_regenerate_applies_confirmed_overrides(self):
        job = self.service.create(job_body())
        regenerated = self.service.regenerate(
            job.song_id,
            {
                "lyrics": "[Verse]\n新的一行\n\n[Chorus]\n新的副歌",
                "style": "gritty rock, 128 BPM",
                "duration_seconds": 222,
            },
        )
        self.assertEqual(regenerated.request.lyrics, "[Verse]\n新的一行\n\n[Chorus]\n新的副歌")
        self.assertEqual(regenerated.request.style, "gritty rock, 128 BPM")
        self.assertEqual(regenerated.request.duration_seconds, 222)
        self.assertEqual(regenerated.request.title, "my: song? (2)")
        self.assertNotEqual(regenerated.request.seed, job.request.seed)

    def test_regenerate_appends_version_number_to_title(self):
        job = self.service.create(job_body())
        first = self.service.regenerate(job.song_id)
        second = self.service.regenerate(job.song_id)
        self.assertEqual(first.request.title, "my: song? (2)")
        self.assertEqual(second.request.title, "my: song? (3)")

        # 从带编号的版本继续重生成，仍按基础歌名递增
        third = self.service.regenerate(first.song_id)
        self.assertEqual(third.request.title, "my: song? (4)")

        # 换一个基础歌名的版本互不影响
        other = self.service.create(job_body(title="another", request_id="request-2"))
        renamed = self.service.regenerate(other.song_id)
        self.assertEqual(renamed.request.title, "another (2)")

    def test_regenerate_unknown_song_raises(self):
        with self.assertRaises(JobNotFoundError):
            self.service.regenerate("missing-song")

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

    def test_download_failure_is_retryable_without_resubmitting(self):
        url = "https://cdn.myqcloud.com/right.mp3"
        self.fake.queries.append({"status": "SUCCESS", "results": [{"nodeId": "41", "url": url}]})
        job = self.service.create(job_body())
        self.service.run_once()  # 提交

        def fail_download(_url):
            raise RunningHubError("下载失败: SSL EOF（来源 cdn.myqcloud.com，已尝试 4 次）")

        self.fake.on_download = fail_download
        self.service.run_once()  # 轮询成功但下载失败
        failed = self.service.get(job.id)
        self.assertEqual(failed.status, "download_failed")
        self.assertEqual(failed.audio_url, url)
        self.assertIn("下载失败", failed.error)
        self.assertEqual(self.fake.submit_calls, 1)
        self.assertFalse((self.data_dir / "music" / job.song_id).exists())

        # 重试下载：重新查询云端并只下载归档，不再提交生成
        self.fake.on_download = None
        self.fake.queries.append({"status": "SUCCESS", "results": [{"nodeId": "41", "url": url}]})
        retried = self.service.retry_download(job.song_id)
        self.assertEqual(retried.status, "running")
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "succeeded")
        self.assertEqual(self.fake.submit_calls, 1)
        target = self.data_dir / "music" / job.song_id / "my song.mp3"
        self.assertEqual(target.read_bytes(), MP3_FRAME)

    def test_cloud_terminal_usage_is_recorded_once(self):
        usage = {
            "consumeCoins": "1.5",
            "consumeMoney": "0.25",
            "thirdPartyConsumeMoney": "0.05",
            "taskCostTime": "35",
        }
        self.service.usage_store = UsageStore(self.data_dir / "usage")
        url = "https://cdn.myqcloud.com/right.mp3"
        self.fake.queries.append(
            {"status": "SUCCESS", "usage": usage, "results": [{"nodeId": "41", "url": url}]}
        )
        job = self.service.create(job_body())
        self.service.run_once()  # 提交
        self.fake.on_download = lambda _url: (_ for _ in ()).throw(RunningHubError("下载失败"))
        self.service.run_once()  # 成功但下载失败，费用已产生
        self.assertEqual(self.service.get(job.id).status, "download_failed")

        self.fake.on_download = None
        self.fake.queries.append(
            {"status": "SUCCESS", "usage": usage, "results": [{"nodeId": "41", "url": url}]}
        )
        self.service.retry_download(job.song_id)
        self.service.run_once()
        completed = self.service.get(job.id)
        self.assertEqual(completed.status, "succeeded")
        self.assertIn("RH币 1.5", completed.status_message or "")
        self.assertIn("¥0.25", completed.status_message or "")

        stats = self.service.usage_store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertAlmostEqual(stats["cloud"]["consume_money"], 0.25)
        self.assertAlmostEqual(stats["cloud"]["consume_coins"], 1.5)

    def test_failed_cloud_job_records_usage(self):
        self.service.usage_store = UsageStore(self.data_dir / "usage")
        self.fake.queries.append(
            {"status": "FAILED", "errorMessage": "boom", "usage": {"consumeCoins": "2"}}
        )
        job = self.service.create(job_body())
        self.service.run_once()  # 提交
        self.service.run_once()  # 失败终态
        self.assertEqual(self.service.get(job.id).status, "failed")
        stats = self.service.usage_store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertAlmostEqual(stats["cloud"]["consume_coins"], 2.0)

    def test_retry_download_accepts_legacy_failed_download(self):
        job = self.service.create(job_body())
        self.service._set_status(job.id, status="running", provider_task_id="rh-legacy")
        self.service._set_status(
            job.id,
            expected="running",
            status="failed",
            status_message="音频下载或归档失败",
            error="下载失败: EOF",
        )
        self.fake.queries.append(
            {"status": "SUCCESS", "results": [{"nodeId": "41", "url": "https://cdn.myqcloud.com/x.mp3"}]}
        )
        retried = self.service.retry_download(job.song_id)
        self.assertEqual(retried.status, "running")
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "succeeded")
        self.assertEqual(self.fake.submit_calls, 0)

    def test_retry_download_rejects_jobs_without_download_result(self):
        job = self.service.create(job_body())
        with self.assertRaises(JobConflictError):
            self.service.retry_download(job.song_id)
        self.service.run_once()
        with self.assertRaises(JobConflictError):
            self.service.retry_download(job.song_id)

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

    def test_create_save_failure_rolls_back_memory_and_never_submits(self):
        with patch.object(self.service, "_save_locked", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.service.create(job_body())
        self.assertEqual(self.service.list(), [])
        self.assertFalse(self.service.run_once())
        self.assertEqual(self.fake.submit_calls, 0)

    def test_permanent_query_error_fails_immediately(self):
        job = self.service.create(job_body())
        self.service.run_once()
        self.fake.queries.append(RunningHubError("RunningHub HTTP 401: unauthorized"))
        self.service.run_once()
        failed = self.service.get(job.id)
        self.assertEqual(failed.status, "failed")
        self.assertIn("401", failed.error)
        self.assertEqual(self.fake.query_calls, 1)

    def test_transient_query_errors_fail_after_retry_limit(self):
        job = self.service.create(job_body())
        self.service.run_once()
        self.fake.queries.extend(
            [RunningHubError("RunningHub 连接失败，请稍后重试")] * MAX_QUERY_RETRIES
        )
        for _ in range(MAX_QUERY_RETRIES - 1):
            self.service.run_once()
            self.assertEqual(self.service.get(job.id).status, "running")
            self.assertIn("自动重试", self.service.get(job.id).status_message)
        self.service.run_once()
        failed = self.service.get(job.id)
        self.assertEqual(failed.status, "failed")
        self.assertIn("连接失败", failed.error)

    def test_brief_network_outage_recovers_without_failing_job(self):
        job = self.service.create(job_body())
        self.service.run_once()
        self.fake.queries.extend([RunningHubError("RunningHub 连接失败，请稍后重试")] * 15)
        for _ in range(15):
            self.service.run_once()
            self.assertEqual(self.service.get(job.id).status, "running")
        self.assertIn("自动重试", self.service.get(job.id).status_message)
        self.fake.queries.append(
            {
                "status": "SUCCESS",
                "results": [
                    {"nodeId": "41", "outputType": "audio", "url": "https://cdn.myqcloud.com/a.mp3"}
                ],
            }
        )
        self.service.run_once()
        succeeded = self.service.get(job.id)
        self.assertEqual(succeeded.status, "succeeded", succeeded.error)
        self.assertEqual(succeeded.query_failures, 0)

    def test_transient_query_error_recovers_and_resets_counter(self):
        job = self.service.create(job_body())
        self.service.run_once()
        self.fake.queries.extend(
            [RunningHubError("RunningHub 连接失败，请稍后重试"), {"status": "RUNNING"}]
        )
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).query_failures, 1)
        self.service.run_once()
        current = self.service.get(job.id)
        self.assertEqual(current.status, "running")
        self.assertEqual(current.query_failures, 0)

    def test_delete_during_submit_cancels_untracked_cloud_task(self):
        job = self.service.create(job_body())
        self.fake.on_submit = lambda _request: self.service.delete_song_jobs(job.song_id)
        self.service.run_once()
        self.assertEqual(self.service.list(), [])
        self.assertEqual(self.fake.cancel_calls, 1)
        self.assertFalse((self.data_dir / "music" / job.song_id).exists())

    def test_delete_before_archive_does_not_restore_song(self):
        self.fake.queries.append(
            {
                "status": "SUCCESS",
                "results": [{"nodeId": "41", "url": "https://cdn.myqcloud.com/a.mp3"}],
            }
        )
        job = self.service.create(job_body())
        self.service.run_once()
        self.assertEqual(self.service.get(job.id).status, "running")
        self.fake.on_download = lambda _url: self.service.delete_song_jobs(job.song_id)
        self.service.run_once()
        self.assertEqual(self.service.list(), [])
        self.assertEqual(self.fake.cancel_calls, 1)
        self.assertFalse((self.data_dir / "music" / job.song_id).exists())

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
    def test_worker_logs_exception_and_returns_instead_of_dying(self):
        def failing_run_once():
            # 模拟单轮异常：先请求停止，保证 _worker 处理完本轮后正常返回
            self.service._stop.set()
            raise RuntimeError("simulated worker failure")

        with patch.object(self.service, "run_once", side_effect=failing_run_once):
            with self.assertLogs("app.job_service", level="ERROR") as captured:
                self.service._worker()
        self.assertTrue(
            any("生成任务后台线程发生异常" in line for line in captured.output)
        )

    def test_worker_continues_to_next_round_after_exception(self):
        calls = []

        def run_once():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("first round failure")
            self.service._stop.set()

        with patch.object(self.service, "run_once", side_effect=run_once):
            with self.assertLogs("app.job_service", level="ERROR"):
                self.service._worker()
        self.assertGreaterEqual(len(calls), 2)


class LocalProgressTests(unittest.TestCase):
    def test_parse_known_stages(self) -> None:
        cases = (
            ("[AR] Score 100/4096", 2.0 + 8.0 * 100 / 4096, "旋律生成"),
            ("[AR] Semantic 1125/2250", 20.0, "编曲生成"),
            ("[NAR] Step 8/16", 60.0, "音频生成"),
            ("[VAE] Tiled decode done: 3 tiles", 98.0, "音频解码完成"),
            ("[Pipeline] Done: 1 tracks", 99.5, "生成完成，准备取回"),
        )
        for line, expected, stage in cases:
            parsed = parse_local_progress(line)
            self.assertIsNotNone(parsed)
            progress, label = parsed
            self.assertAlmostEqual(progress, expected, places=1)
            self.assertEqual(label, stage)

    def test_parse_ignores_unrelated_lines(self) -> None:
        self.assertIsNone(parse_local_progress("[Server] Listening on 127.0.0.1:8087"))


class FakeLocalEngine:
    """只提供日志读取的本地引擎桩，用于测试进度合并。"""

    def __init__(self) -> None:
        self.text = ""

    def log_size(self) -> int:
        return len(self.text)

    def read_log_since(self, offset: int) -> tuple[str, int]:
        return self.text[offset:], len(self.text)

    def models_ready(self) -> bool:
        return True


class LocalProgressMonotonicTests(unittest.TestCase):
    def test_stage_reset_does_not_move_progress_backwards(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary) / "data"
            settings = SettingsStore(data_dir / "settings.json")
            engine = FakeLocalEngine()
            service = GenerationJobService(
                data_dir, settings, FakeClient(), poll_interval=0, local_engine=engine
            )
            try:
                job = service.create(job_body())
                engine.text = "[AR] Semantic 2250/2250\n"
                service._drain_local_log(job)  # 首次只对齐日志游标
                self.assertNotIn(job.id, service._local_progress)

                engine.text += "[NAR] Step 4/16\n"
                service._drain_local_log(job)
                self.assertEqual(service._local_progress[job.id], (45.0, "音频生成"))

                # 引擎在阶段切换时重复输出低百分比的行，进度必须保持 45%
                engine.text += "[Store] Load NAR\n"
                service._drain_local_log(job)
                self.assertEqual(service._local_progress[job.id], (45.0, "加载音频模型"))

                engine.text += "[VAE] Track decode\n"
                service._drain_local_log(job)
                self.assertEqual(service._local_progress[job.id], (90.0, "音频解码"))
            finally:
                service.close()


class DurationCapTests(unittest.TestCase):
    def test_default_is_300(self) -> None:
        with patch.dict(os.environ, {"YUE2_TEST_DURATION_SECONDS": ""}):
            self.assertEqual(duration_cap(), 300.0)

    def test_test_mode_shortens(self) -> None:
        with patch.dict(os.environ, {"YUE2_TEST_DURATION_SECONDS": "60"}):
            self.assertEqual(duration_cap(), 60.0)

    def test_clamped_to_valid_range(self) -> None:
        with patch.dict(os.environ, {"YUE2_TEST_DURATION_SECONDS": "5"}):
            self.assertEqual(duration_cap(), 15.0)
        with patch.dict(os.environ, {"YUE2_TEST_DURATION_SECONDS": "999"}):
            self.assertEqual(duration_cap(), 300.0)


class FakeVramLocalEngine:
    def __init__(self) -> None:
        self.closed = 0
        self.running = True
        self.started = 0
        self.submitted = 0

    def close(self) -> None:
        self.closed += 1
        self.running = False

    def is_available(self) -> bool:
        return self.running

    def models_ready(self) -> bool:
        return True

    def installed(self) -> bool:
        return True

    def log_size(self) -> int:
        return 0

    def start(self) -> None:
        self.started += 1

    def wait_until_ready(self) -> None:
        return None

    def submit(self, request) -> str:
        self.submitted += 1
        return "local-task"


class LocalEngineVramPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.engine = FakeVramLocalEngine()
        self.service = GenerationJobService(
            self.data_dir,
            self.settings,
            FakeClient(),
            local_engine=self.engine,
            poll_interval=0,
        )

    def tearDown(self) -> None:
        self.service.close()
        self.temporary_directory.cleanup()

    def _arm(self, idle_at: float = 1000.0) -> None:
        self.service._engine_in_use = True
        self.service._last_local_idle_at = idle_at

    def test_resident_policy_never_releases(self) -> None:
        self._arm()
        self.settings.update(SettingsUpdate(vram_policy="resident"))
        self.assertFalse(self.service.maybe_release_local_engine(now=99999))
        self.assertEqual(self.engine.closed, 0)

    def test_release_policy_waits_thirty_seconds(self) -> None:
        self._arm()
        self.settings.update(SettingsUpdate(vram_policy="release"))
        self.assertFalse(self.service.maybe_release_local_engine(now=1029))
        self.assertEqual(self.engine.closed, 0)
        self.assertTrue(self.service.maybe_release_local_engine(now=1030))
        self.assertEqual(self.engine.closed, 1)
        self.assertFalse(self.service._engine_in_use)

    def test_idle_policy_uses_configured_minutes(self) -> None:
        self._arm()
        self.settings.update(SettingsUpdate(vram_policy="idle", vram_idle_minutes=5))
        self.assertFalse(self.service.maybe_release_local_engine(now=1299))
        self.assertTrue(self.service.maybe_release_local_engine(now=1300))
        self.assertEqual(self.engine.closed, 1)

    def test_active_local_job_blocks_release(self) -> None:
        self.settings.update(
            SettingsUpdate(generation_engine="local", vram_policy="release")
        )
        job = self.service.create(job_body())
        self.assertEqual(job.provider, "local")
        self._arm()
        self.assertFalse(self.service.maybe_release_local_engine(now=99999))
        self.assertEqual(self.engine.closed, 0)

    def test_manual_release_and_cloud_switch_release_immediately_when_idle(self) -> None:
        self._arm()
        result = self.service.release_local_engine()
        self.assertTrue(result["released"])
        self.assertEqual(self.engine.closed, 1)

        self.service._engine_in_use = True
        self.service.request_local_engine_release()
        self.assertEqual(self.engine.closed, 2)
        self.assertFalse(self.service._engine_in_use)


class LocalGpuGateTests(unittest.TestCase):
    """无独显或显存不足时禁止本地生成；读不到容量时在提交前复核。"""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.settings.update(SettingsUpdate(generation_engine="local"))
        self.engine = FakeVramLocalEngine()
        self.service: GenerationJobService | None = None

    def tearDown(self) -> None:
        if self.service is not None:
            self.service.close()
        self.temporary_directory.cleanup()

    def _service(self, probe: GpuProbe) -> GenerationJobService:
        self.service = GenerationJobService(
            self.data_dir,
            self.settings,
            FakeClient(),
            local_engine=self.engine,
            poll_interval=0,
            local_gpu_probe=lambda: probe,
        )
        return self.service

    def test_static_low_vram_blocks_before_starting_engine(self) -> None:
        service = self._service(
            GpuProbe(False, "GTX 750", 2048, "nvidia-smi", "显存约 2.0 GB，低于所需的 6 GB")
        )
        job = service.create(job_body())
        service._submit_local(job)

        stored = service.get(job.id)
        self.assertEqual(stored.status, "failed")
        self.assertEqual(stored.status_message, "本机显卡不满足本地生成要求")
        self.assertIn("6 GB", stored.error or "")
        self.assertEqual(self.engine.started, 0)
        self.assertEqual(self.engine.submitted, 0)
        self.assertFalse(service._engine_in_use)

    def test_runtime_recheck_closes_engine_when_vram_below_requirement(self) -> None:
        service = self._service(
            GpuProbe(None, None, None, "unknown", "无法读取显卡显存的可靠容量")
        )
        job = service.create(job_body())
        with patch("app.job_service.runtime_total_vram_mib", return_value=4096):
            service._submit_local(job)

        stored = service.get(job.id)
        self.assertEqual(stored.status, "failed")
        self.assertIn("6 GB", stored.error or "")
        self.assertEqual(self.engine.started, 1)
        self.assertEqual(self.engine.closed, 1)
        self.assertEqual(self.engine.submitted, 0)
        self.assertFalse(service._engine_in_use)

    def test_runtime_recheck_submits_when_vram_is_enough(self) -> None:
        service = self._service(
            GpuProbe(None, None, None, "unknown", "无法读取显卡显存的可靠容量")
        )
        job = service.create(job_body())
        with patch("app.job_service.runtime_total_vram_mib", return_value=6144):
            service._submit_local(job)

        stored = service.get(job.id)
        self.assertEqual(stored.status, "running")
        self.assertEqual(self.engine.started, 1)
        self.assertEqual(self.engine.closed, 0)
        self.assertEqual(self.engine.submitted, 1)
        # 6 GB 可生成，但不能常驻显存
        self.assertTrue(service._resident_blocked)

    def test_six_gigabyte_card_disables_resident_policy(self) -> None:
        service = self._service(
            GpuProbe(True, "GTX 1660", 6144, "nvidia-smi", "可本地生成，但不支持常驻显存", False)
        )
        self.settings.update(SettingsUpdate(vram_policy="resident"))
        job = service.create(job_body())
        service._submit_local(job)

        self.assertEqual(service.get(job.id).status, "running")
        self.assertTrue(service._resident_blocked)
        service._set_status(
            job.id, expected="running", status="succeeded", status_message="完成"
        )
        service._last_local_idle_at = 1000.0
        # 常驻被禁用后按定时释放处理：空闲不足 10 分钟不释放，达到后释放
        self.assertFalse(service.maybe_release_local_engine(now=1500))
        self.assertTrue(service.maybe_release_local_engine(now=1600))
        self.assertEqual(self.engine.closed, 1)


class FakeOomLocalEngine(FakeVramLocalEngine):
    """可设定退出码、状态与日志内容的本地引擎桩。"""

    def __init__(self, *, exit_code=None, status_value="failed", text=""):
        super().__init__()
        self.exit_code = exit_code
        self.status_value = status_value
        self.text = text

    def log_size(self) -> int:
        return len(self.text)

    def read_log_since(self, offset: int) -> tuple[str, int]:
        return self.text[offset:], len(self.text)

    def status(self, task_id: str) -> str:
        if isinstance(self.status_value, Exception):
            raise self.status_value
        return self.status_value

    def process_exit_code(self) -> int | None:
        return self.exit_code

    def log_tail(self, lines: int = 12) -> str:
        content = [line for line in self.text.splitlines() if line.strip()][-lines:]
        return "：" + " / ".join(content) if content else ""


class LocalOomHandlingTests(unittest.TestCase):
    """OOM 与引擎崩溃的失败路径：快速失败并给出明确提示。"""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.settings.update(SettingsUpdate(generation_engine="local"))
        self.service = None

    def tearDown(self) -> None:
        if self.service is not None:
            self.service.close()
        self.temporary_directory.cleanup()

    def _started_job(self, engine: FakeOomLocalEngine):
        self.service = GenerationJobService(
            self.data_dir, self.settings, FakeClient(), local_engine=engine, poll_interval=0
        )
        job = self.service.create(job_body())
        self.service._set_status(
            job.id, expected="queued", status="running", provider_task_id="local-task"
        )
        running = self.service.get(job.id)
        self.service._drain_local_log(running)  # 对齐日志游标
        return running

    def test_engine_reports_failed_with_oom_log(self) -> None:
        engine = FakeOomLocalEngine()
        job = self._started_job(engine)
        engine.text += "CUDA error: out of memory\n"
        self.service._poll_local(job)

        stored = self.service.get(job.id)
        self.assertEqual(stored.status, "failed")
        self.assertEqual(stored.status_message, "本地生成显存不足（OOM）")
        self.assertIn("OOM", stored.error or "")
        self.assertEqual(stored.query_failures, 0)

    def test_engine_crash_fails_immediately_with_oom(self) -> None:
        engine = FakeOomLocalEngine(
            exit_code=1, status_value=LocalEngineUnavailable("引擎未就绪")
        )
        job = self._started_job(engine)
        engine.text += "ggml_cuda: out of memory\n"
        self.service._poll_local(job)

        stored = self.service.get(job.id)
        self.assertEqual(stored.status, "failed")
        self.assertEqual(stored.status_message, "本地生成显存不足（OOM）")
        self.assertEqual(stored.query_failures, 0)
        logs = self.service.logs.tail(job.id)["lines"]
        self.assertTrue(any("最后输出" in line for line in logs))

    def test_engine_crash_without_oom_reports_exit_code(self) -> None:
        engine = FakeOomLocalEngine(
            exit_code=3, status_value=LocalEngineUnavailable("引擎未就绪")
        )
        job = self._started_job(engine)
        engine.text += "engine stopped unexpectedly\n"
        self.service._poll_local(job)

        stored = self.service.get(job.id)
        self.assertEqual(stored.status, "failed")
        self.assertEqual(stored.status_message, "本地引擎已退出，生成中断")
        self.assertIn("退出码 3", stored.error or "")
        self.assertEqual(stored.query_failures, 0)


if __name__ == "__main__":
    unittest.main()
