"""审计批次 E：日志脱敏、模型哈希校验、取消定位与信息暴露收敛。"""

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "aligner"))

from fastapi.testclient import TestClient

import align_worker
from app.assistant_tools import ToolContext, ToolError, _cancel
from app.job_service import (
    JobConflictError,
    JobNotFoundError,
    _sanitize_log_line,
)
from app.main import create_app
from app.models import GenerationJob, GenerationRequest, Song
from app.runninghub_client import _sanitize_response_detail
from app.settings_store import SettingsStore
from app.yue2_engine import ModelDownloader
from app.yue2_engine import verify_model_sha256 as verify_yue2_model
from app.alignment_setup import _safe_hf_endpoint


class LogSanitizeTests(unittest.TestCase):
    def test_windows_absolute_path_replaced(self):
        line = r"模型加载失败：D:\资料\my-project\models\YuE2.gguf 不存在"
        result = _sanitize_log_line(line)
        self.assertNotIn(r"D:\资料", result)
        self.assertNotIn("my-project", result)
        self.assertIn("<path>", result)
        self.assertIn("模型加载失败", result)

    def test_bearer_and_secret_values_replaced(self):
        line = (
            'HTTP 401: {"api_key":"sk-abc","Authorization":"Bearer token-123"} '
            "token=url-secret"
        )
        result = _sanitize_log_line(line)
        for secret in ("sk-abc", "token-123", "url-secret"):
            self.assertNotIn(secret, result)
        self.assertIn("<redacted>", result)

    def test_plain_chinese_log_unchanged(self):
        line = "本地引擎已就绪，正在生成第 1 段歌词"
        self.assertEqual(_sanitize_log_line(line), line)

    def test_response_detail_is_sanitized(self):
        detail = _sanitize_response_detail(
            '{"api_key":"abc","path":"C:\\Users\\me\\secret\\x.gguf"}'
        )
        self.assertNotIn("abc", detail)
        self.assertNotIn("C:\\Users", detail)
        self.assertIn("<redacted>", detail)
        self.assertIn("<path>", detail)


class ModelSha256Tests(unittest.TestCase):
    def _write_model(self, directory: Path, data: bytes = b"GGUF-model-bytes") -> Path:
        path = directory / "model.gguf"
        path.write_bytes(data)
        return path

    def test_mismatched_sidecar_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write_model(Path(temporary))
            (path.parent / (path.name + ".sha256")).write_text("0" * 64 + "\n")
            ok, reason = verify_yue2_model(path)
        self.assertFalse(ok)
        self.assertIn("SHA256", reason)

    def test_matching_sidecar_passes(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write_model(Path(temporary))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            (path.parent / (path.name + ".sha256")).write_text(digest + "\n")
            ok, _ = verify_yue2_model(path)
        self.assertTrue(ok)

    def test_missing_sidecar_writes_first_trust_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write_model(Path(temporary))
            ok, _ = verify_yue2_model(path)
            sidecar = path.parent / (path.name + ".sha256")
            self.assertTrue(ok)
            self.assertTrue(sidecar.is_file())
            self.assertEqual(
                sidecar.read_text(encoding="utf-8").strip(),
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )

    def test_align_worker_rejects_mismatched_sidecar(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write_model(Path(temporary))
            (path.parent / (path.name + ".sha256")).write_text("f" * 64 + "\n")
            ok, reason = align_worker.verify_model_sha256(path)
        self.assertFalse(ok)
        self.assertIn("SHA256", reason)

    def test_align_worker_accepts_matching_sidecar(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write_model(Path(temporary))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            (path.parent / (path.name + ".sha256")).write_text(digest + "\n")
            ok, _ = align_worker.verify_model_sha256(path)
        self.assertTrue(ok)

    def test_align_worker_prefix_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = self._write_model(Path(temporary))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            ok, _ = align_worker.verify_model_sha256(path, expected_prefix=digest[:8])
            self.assertTrue(ok)
            bad, reason = align_worker.verify_model_sha256(path, expected_prefix="00000000")
        self.assertFalse(bad)
        self.assertIn("前缀", reason)


class HfEndpointWhitelistTests(unittest.TestCase):
    def test_invalid_yue2_endpoint_falls_back(self):
        with patch.dict(
            os.environ,
            {"HF_ENDPOINT": "https://evil.example", "KARAOKE_YUE2_MODEL_BASE": ""},
            clear=True,
        ):
            urls = ModelDownloader._default_base_urls()
        self.assertTrue(any("hf-mirror.com" in url for url in urls))
        self.assertFalse(any("evil.example" in url for url in urls))

    def test_allowed_yue2_endpoint_used(self):
        with patch.dict(
            os.environ,
            {"HF_ENDPOINT": "https://www.modelscope.cn", "KARAOKE_YUE2_MODEL_BASE": ""},
            clear=True,
        ):
            urls = ModelDownloader._default_base_urls()
        self.assertTrue(urls[0].startswith("https://www.modelscope.cn/"))

    def test_alignment_setup_whitelist(self):
        self.assertEqual(_safe_hf_endpoint("https://evil.example"), "https://hf-mirror.com")
        self.assertEqual(_safe_hf_endpoint("https://hf-mirror.com/"), "https://hf-mirror.com")
        self.assertEqual(_safe_hf_endpoint("https://huggingface.co"), "https://huggingface.co")

    def test_align_worker_whitelist(self):
        self.assertEqual(
            align_worker.resolve_hf_endpoint("https://evil.example"),
            "https://hf-mirror.com",
        )
        self.assertEqual(
            align_worker.resolve_hf_endpoint("https://huggingface.co"),
            "https://huggingface.co",
        )
        self.assertEqual(align_worker.resolve_hf_endpoint(""), "https://hf-mirror.com")


class FakeJobs:
    def __init__(self, jobs: list[GenerationJob]) -> None:
        self._jobs = list(jobs)
        self.cancelled: list[str] = []

    def list(self) -> list[GenerationJob]:
        return list(self._jobs)

    def cancel(self, job_id: str) -> GenerationJob:
        for job in self._jobs:
            if job.id != job_id:
                continue
            if job.status not in {"queued", "submitting", "running"}:
                raise JobConflictError("当前状态无法安全取消")
            job.status = "cancelled"
            self.cancelled.append(job_id)
            return job
        raise JobNotFoundError("生成任务不存在")


class FakeLibrary:
    def __init__(self, songs: list[Song]) -> None:
        self._songs = list(songs)

    def list(self) -> list[Song]:
        return list(self._songs)

    def get(self, song_id: str) -> Song:
        for song in self._songs:
            if song.id == song_id:
                return song
        raise KeyError(song_id)


def _song(song_id: str, title: str) -> Song:
    return Song(
        id=song_id,
        title=title,
        status="ready",
        lyrics_status="ready",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _job(job_id: str, song_id: str, status: str = "running") -> GenerationJob:
    return GenerationJob(
        id=job_id,
        song_id=song_id,
        status=status,
        request=GenerationRequest(
            title="夜路", duration_seconds=180, steps=32, cfg=1.0, seed=1
        ),
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _context(jobs: FakeJobs, songs: FakeLibrary) -> ToolContext:
    return ToolContext(
        jobs=jobs,
        library=songs,
        explicit_generation=False,
        generation_request_id="req-1",
        emit=lambda event: None,
    )


class CancelGenerationTests(unittest.TestCase):
    def test_cancel_by_job_id_reports_song_title(self):
        jobs = FakeJobs([_job("job-1", "song-1")])
        ctx = _context(jobs, FakeLibrary([_song("song-1", "夜路")]))
        result = _cancel({"job_id": "job-1"}, ctx)
        self.assertEqual(result["job"]["status"], "cancelled")
        self.assertEqual(result["song_title"], "夜路")
        self.assertIn("夜路", result["note"])

    def test_cancel_by_song_id(self):
        jobs = FakeJobs([_job("job-1", "song-1")])
        ctx = _context(jobs, FakeLibrary([_song("song-1", "夜路")]))
        result = _cancel({"song": "song-1"}, ctx)
        self.assertEqual(result["job"]["id"], "job-1")
        self.assertEqual(jobs.cancelled, ["job-1"])

    def test_default_cancel_reports_song_title(self):
        jobs = FakeJobs([_job("job-1", "song-1")])
        ctx = _context(jobs, FakeLibrary([_song("song-1", "夜路")]))
        result = _cancel({}, ctx)
        self.assertIn("夜路", result["note"])

    def test_multi_song_match_refuses_to_cancel(self):
        jobs = FakeJobs([_job("job-1", "song-1"), _job("job-2", "song-2")])
        ctx = _context(
            jobs, FakeLibrary([_song("song-1", "夜路"), _song("song-2", "夜色")])
        )
        with self.assertRaises(ToolError) as caught:
            _cancel({"song": "夜"}, ctx)
        self.assertIn("多首", str(caught.exception))
        self.assertIn("歌曲 ID", str(caught.exception))
        self.assertEqual(jobs.cancelled, [])

    def test_unknown_song_refuses_to_cancel(self):
        jobs = FakeJobs([_job("job-1", "song-1")])
        ctx = _context(jobs, FakeLibrary([_song("song-1", "夜路")]))
        with self.assertRaises(ToolError) as caught:
            _cancel({"song": "不存在的歌"}, ctx)
        self.assertIn("没找到", str(caught.exception))
        self.assertEqual(jobs.cancelled, [])

    def test_song_without_active_job_refuses_to_cancel(self):
        jobs = FakeJobs([_job("job-1", "song-1", status="succeeded")])
        ctx = _context(jobs, FakeLibrary([_song("song-1", "夜路")]))
        with self.assertRaises(ToolError) as caught:
            _cancel({"song": "夜路"}, ctx)
        self.assertIn("没有可取消", str(caught.exception))
        self.assertEqual(jobs.cancelled, [])

    def test_multiple_active_jobs_refuse_to_cancel(self):
        jobs = FakeJobs(
            [_job("job-1", "song-1"), _job("job-2", "song-1")]
        )
        ctx = _context(jobs, FakeLibrary([_song("song-1", "夜路")]))
        with self.assertRaises(ToolError) as caught:
            _cancel({"song": "夜路"}, ctx)
        self.assertIn("多个", str(caught.exception))
        self.assertEqual(jobs.cancelled, [])


class InfoExposureTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.client = TestClient(
            create_app(self.settings, data_dir=self.data_dir)
        )

    def tearDown(self):
        self.client.close()
        self.temporary_directory.cleanup()

    def test_songs_folder_relative_hides_home(self):
        body = self.client.get("/api/songs/folder").json()
        self.assertTrue(body["ok"])
        home = str(Path.home())
        self.assertNotIn(home, body["folder_relative"])
        self.assertNotIn(home, str(body["exists"]))
        self.assertIsInstance(body["folder_relative"], str)
        self.assertIsInstance(body["exists"], bool)
        self.assertIn("folder", body)
        self.assertIn("path", body)
        self.assertNotRegex(body["folder_relative"], r"^[A-Za-z]:\\")

    def test_engine_status_hides_gpu_model_and_memory(self):
        probe = SimpleNamespace(
            supported=True,
            name="NVIDIA GeForce RTX 4090",
            total_mib=24564,
            source="nvidia-smi",
            resident_allowed=True,
            reason="检测到 NVIDIA GeForce RTX 4090，显存约 24.0 GB",
        )
        with patch("app.main.probe_gpu", return_value=probe):
            body = self.client.get("/api/generation/engine").json()
        hardware = body["hardware"]
        self.assertTrue(hardware["supported"])
        self.assertTrue(hardware["resident_allowed"])
        self.assertEqual(hardware["name"], "GPU")
        self.assertIsNone(hardware["total_mib"])
        payload = json.dumps(hardware, ensure_ascii=False)
        self.assertNotIn("4090", payload)
        self.assertNotIn("24.0", payload)


if __name__ == "__main__":
    unittest.main()
