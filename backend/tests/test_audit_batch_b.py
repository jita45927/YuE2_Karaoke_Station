"""批次 B1（P2-S1 + P2-S2）回归测试：跨站请求防护与导入大小上限。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.job_service import GenerationJobService  # noqa: E402
from app.main import create_app  # noqa: E402
from app.settings_store import SettingsStore  # noqa: E402
from test_jobs import FakeClient, MP3_FRAME  # noqa: E402

JSON_HEADER = {"Content-Type": "application/json"}


class StateChangingRequestGuardTests(unittest.TestCase):
    """P2-S1：无 body 的状态变更端点必须拒绝跨站请求并要求 JSON。"""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.fake = FakeClient()
        self.jobs = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)
        self.client = TestClient(
            create_app(self.settings, data_dir=self.data_dir, job_service=self.jobs),
            raise_server_exceptions=False,
        )

    def tearDown(self):
        self.client.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    def test_cross_site_origin_is_rejected(self):
        response = self.client.post(
            "/api/generation/jobs/purge-failed",
            headers={"Origin": "https://evil.example", **JSON_HEADER},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "拒绝来自其他站点的请求")

    def test_local_origin_with_json_is_allowed(self):
        response = self.client.post(
            "/api/generation/jobs/purge-failed",
            headers={"Origin": "http://127.0.0.1:5173", **JSON_HEADER},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["removed_jobs"], 0)

    def test_missing_json_content_type_is_rejected(self):
        response = self.client.post("/api/generation/jobs/purge-failed")
        self.assertEqual(response.status_code, 415)
        self.assertEqual(response.json()["detail"], "状态变更请求必须使用 application/json")

    def test_multipart_import_is_exempt_from_json_requirement(self):
        response = self.client.post(
            "/api/songs/import",
            files={"audio": ("正常.mp3", MP3_FRAME, "audio/mpeg")},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "ready")


class ImportSizeLimitTests(unittest.TestCase):
    """P2-S2：导入音频必须有大小上限，超限返回 413 且不落盘。"""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.fake = FakeClient()
        self.jobs = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)
        self.client = TestClient(
            create_app(self.settings, data_dir=self.data_dir, job_service=self.jobs),
            raise_server_exceptions=False,
        )

    def tearDown(self):
        self.client.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    def test_oversized_audio_is_rejected_without_importing(self):
        with patch("app.main.MAX_IMPORT_BYTES", 64):
            response = self.client.post(
                "/api/songs/import",
                files={"audio": ("过大.mp3", MP3_FRAME * 8, "audio/mpeg")},
            )
        self.assertEqual(response.status_code, 413, response.text)
        self.assertIn("50 MB", response.json()["detail"])
        self.assertEqual(self.client.get("/api/songs").json(), [])

    def test_normal_import_keeps_lyrics_state_readable(self):
        response = self.client.post(
            "/api/songs/import",
            files={
                "audio": ("正常.mp3", MP3_FRAME * 8, "audio/mpeg"),
                "lrc": ("正常.lrc", "[00:01.00]第一行\n[00:05.00]第二行\n".encode(), "text/plain"),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        song_id = response.json()["id"]
        state = self.client.get(f"/api/songs/{song_id}/lyrics/state")
        self.assertEqual(state.status_code, 200, state.text)
        self.assertEqual([line["text"] for line in state.json()["lines"]], ["第一行", "第二行"])


if __name__ == "__main__":
    unittest.main()
