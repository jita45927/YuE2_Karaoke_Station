import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.job_service import GenerationJobService, JobConflictError
from app.models import CreateGenerationJobRequest, GenerationRequest
from app.settings_store import SettingsStore, SettingsUpdate
from app.yue2_engine import (
    ModelDownloader,
    _parse_multipart,
    request_payload,
)

MP3 = b"\xff\xfb\x90\x00" + bytes(400)


def generation_request(**changes) -> GenerationRequest:
    values = {
        "title": "本地测试",
        "style": "city pop",
        "lyrics": "line one\nline two",
        "duration_seconds": 300,
        "cot": "full",
        "steps": 32,
        "cfg": 1.0,
        "seed": 123,
        "lm_seed": 456,
    }
    values.update(changes)
    return GenerationRequest(**values)


class RequestMappingTests(unittest.TestCase):
    def test_generation_request_maps_to_engine_fields(self) -> None:
        payload = request_payload(generation_request())
        self.assertEqual(payload["duration"], 300)
        self.assertEqual(payload["cfg_scale"], 1.0)
        self.assertEqual(payload["lm_seed"], 456)
        self.assertEqual(payload["seed"], 123)
        self.assertEqual(payload["output_format"], "mp3")
        self.assertEqual(payload["lm_batch_size"], 1)
        self.assertEqual(payload["synth_batch_size"], 1)

    def test_missing_lm_seed_falls_back_to_acoustic_seed(self) -> None:
        payload = request_payload(generation_request(lm_seed=None))
        self.assertEqual(payload["lm_seed"], 123)

    def test_multipart_parse_keeps_binary_audio_intact(self) -> None:
        audio = b"ID3" + bytes(range(256)) + b"\r\n"
        body = (
            b"--boundary\r\n"
            b"Content-Type: application/json\r\n\r\n"
            b'{"abc":"X:1"}\r\n'
            b"--boundary\r\n"
            b"Content-Type: audio/mpeg\r\n\r\n"
            + audio
            + b"\r\n--boundary--\r\n"
        )
        parts = _parse_multipart(body, "multipart/mixed; boundary=boundary")
        audio_parts = [content for head, content in parts if "audio/" in head.lower()]
        self.assertEqual(audio_parts, [audio])


class ModelDownloaderStateTests(unittest.TestCase):
    def _write_model(self, directory: Path, name: str, size: int) -> None:
        path = directory / name
        path.write_bytes(b"GGUF" + bytes(size - 4))

    def test_ready_when_both_files_complete(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = (("a.gguf", 64), ("b.gguf", 32))
            self._write_model(directory, "a.gguf", 64)
            self._write_model(directory, "b.gguf", 32)
            downloader = ModelDownloader(directory, files=files)
            self.assertTrue(downloader.is_ready())
            self.assertEqual(downloader.snapshot()["state"], "ready")

    def test_partial_file_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "a.gguf").write_bytes(b"GGUF" + bytes(10))
            downloader = ModelDownloader(
                directory, files=(("a.gguf", 64), ("b.gguf", 32))
            )
            self.assertFalse(downloader.is_ready())
            self.assertEqual(downloader.snapshot()["state"], "idle")


class FakeLocalEngine:
    def __init__(self) -> None:
        self.ready = True
        self.submit_calls = 0
        self.status_calls = 0
        self.cancel_calls = 0
        self.audio = MP3

    def models_ready(self) -> bool:
        return self.ready

    def start(self) -> None:
        pass

    def wait_until_ready(self, timeout: float = 0) -> None:
        pass

    def submit(self, request):
        self.submit_calls += 1
        return "local-task"

    def status(self, job_id: str) -> str:
        self.status_calls += 1
        return "done" if self.status_calls > 1 else "running"

    def fetch_audio(self, job_id: str) -> bytes:
        return self.audio

    def cancel(self, job_id: str) -> None:
        self.cancel_calls += 1


class FakeCloudClient:
    def submit(self, request):
        raise AssertionError("本地模式不应提交云端")

    def query(self, task_id):
        raise AssertionError("本地模式不应查询云端")

    def download(self, url):
        raise AssertionError("本地模式不应下载云端文件")

    def cancel(self, task_id):
        raise AssertionError("本地模式不应取消云端任务")


def job_body(**changes) -> CreateGenerationJobRequest:
    values = {
        "title": "本地歌曲",
        "style": "synth pop",
        "lyrics": "line one\nline two",
        "duration_seconds": 300,
        "cot": "full",
        "steps": 32,
        "cfg": 1.0,
        "seed": 7,
    }
    values.update(changes)
    return CreateGenerationJobRequest(**values)


class LocalJobServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.settings.update(SettingsUpdate(generation_engine="local"))
        self.local = FakeLocalEngine()
        self.service = GenerationJobService(
            self.data_dir,
            self.settings,
            FakeCloudClient(),
            local_engine=self.local,
            poll_interval=0,
        )

    def tearDown(self) -> None:
        self.service.close()
        self.temporary_directory.cleanup()

    def test_local_job_submits_polls_and_archives(self) -> None:
        job = self.service.create(job_body())
        self.assertEqual(job.provider, "local")

        self.service.run_once()
        self.assertEqual(self.local.submit_calls, 1)
        running = self.service.get(job.id)
        self.assertEqual(running.status, "running")
        self.assertEqual(running.provider_task_id, "local-task")

        self.service.run_once()
        self.assertEqual(self.local.status_calls, 1)
        self.assertEqual(self.service.get(job.id).status, "running")

        self.service.run_once()
        done = self.service.get(job.id)
        self.assertEqual(done.status, "succeeded")
        target = self.data_dir / "music" / job.song_id / "本地歌曲.mp3"
        self.assertEqual(target.read_bytes(), MP3)
        manifest = (target.parent / "manifest.json").read_text(encoding="utf-8")
        self.assertIn('"provider": "local"', manifest)

    def test_create_rejects_local_job_until_models_ready(self) -> None:
        self.local.ready = False
        with self.assertRaises(JobConflictError):
            self.service.create(job_body())

    def test_cancel_running_local_job(self) -> None:
        job = self.service.create(job_body())
        self.service.run_once()
        cancelled = self.service.cancel(job.id)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(self.local.cancel_calls, 1)
