"""批次 A（P1）回归测试：任务库容错、导入歌词入库、歌词行索引统一。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app.job_service import GenerationJobService  # noqa: E402
from app.lrc import parse_lrc  # noqa: E402
from app.main import create_app  # noqa: E402
from app.settings_store import SettingsStore  # noqa: E402
from test_jobs import FakeClient, MP3_FRAME, job_body  # noqa: E402


class JobStoreRecoveryTests(unittest.TestCase):
    """A2：jobs.json 损坏或字段不兼容时不应阻断后端启动。"""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = SettingsStore(self.data_dir / "settings.json")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _new_service(self):
        return GenerationJobService(self.data_dir, self.settings, FakeClient(), poll_interval=0)

    def test_corrupt_file_is_quarantined_and_service_starts(self):
        (self.data_dir / "jobs.json").write_text("{ broken json", encoding="utf-8")
        service = self._new_service()
        try:
            self.assertEqual(service.list(), [])
            quarantined = list(self.data_dir.glob("jobs.json.corrupt-*"))
            self.assertEqual(len(quarantined), 1)
            self.assertFalse((self.data_dir / "jobs.json").exists())
        finally:
            service.close()

    def test_invalid_record_is_skipped(self):
        service = self._new_service()
        try:
            job = service.create(job_body())
        finally:
            service.close()
        payload = json.loads((self.data_dir / "jobs.json").read_text(encoding="utf-8"))
        payload["jobs"].append({"id": "broken", "status": "not-a-status"})
        (self.data_dir / "jobs.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

        reloaded = self._new_service()
        try:
            self.assertEqual([item.id for item in reloaded.list()], [job.id])
        finally:
            reloaded.close()


class ImportedLyricsTests(unittest.TestCase):
    """A3：导入 LRC 必须写入 manifest 与 lyrics.txt，歌词面板才有内容。"""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs = GenerationJobService(
            self.data_dir, SettingsStore(self.data_dir / "settings.json"), FakeClient(), poll_interval=0
        )
        self.client = TestClient(
            create_app(
                SettingsStore(self.data_dir / "settings.json"),
                data_dir=self.data_dir,
                job_service=self.jobs,
            ),
            raise_server_exceptions=False,
        )

    def tearDown(self):
        self.client.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    def _import(self, lrc_bytes: bytes):
        response = self.client.post(
            "/api/songs/import",
            files={
                "audio": ("导入歌.mp3", MP3_FRAME * 8, "audio/mpeg"),
                "lrc": ("导入歌.lrc", lrc_bytes, "text/plain"),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_import_registers_manifest_lyrics_and_lyrics_txt(self):
        song = self._import("[00:01.00]第一行\n[00:05.00]第二行\n[00:09.00]第三行\n".encode())
        song_dir = self.data_dir / "music" / song["id"]
        manifest = json.loads((song_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["lyrics"]["lines"]), 3)
        self.assertEqual(song["lyrics_status"], "ready")
        self.assertTrue((song_dir / "lyrics.txt").is_file())

        state = self.client.get(f"/api/songs/{song['id']}/lyrics/state").json()
        self.assertEqual([line["text"] for line in state["lines"]], ["第一行", "第二行", "第三行"])

    def test_gbk_lrc_is_decoded_on_import(self):
        song = self._import("[00:01.00]中文歌词\n".encode("gbk"))
        state = self.client.get(f"/api/songs/{song['id']}/lyrics/state").json()
        self.assertEqual([line["text"] for line in state["lines"]], ["中文歌词"])


class LyricLineIndexTests(unittest.TestCase):
    """A4：一行多时间戳、纯时间戳占位行不应导致界面与编辑行号错位。"""

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.jobs = GenerationJobService(self.data_dir, self.settings, FakeClient(), poll_interval=0)
        self.client = TestClient(
            create_app(self.settings, data_dir=self.data_dir, job_service=self.jobs),
            raise_server_exceptions=False,
        )

    def tearDown(self):
        self.client.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    def test_parse_lrc_expands_multi_timestamp_and_drops_blank_lines(self):
        lines = parse_lrc("[00:01.00][00:05.00]副歌\n[00:03.00]\n[00:09.00]尾声\n")
        self.assertEqual([line["text"] for line in lines], ["副歌", "副歌", "尾声"])
        self.assertEqual([line["start_seconds"] for line in lines], [1.0, 5.0, 9.0])

    def test_edit_targets_visible_line(self):
        response = self.client.post(
            "/api/songs/import",
            files={
                "audio": ("多时间戳.mp3", MP3_FRAME * 8, "audio/mpeg"),
                "lrc": ("多时间戳.lrc", "[00:01.00][00:05.00]副歌\n[00:09.00]尾声\n".encode(), "text/plain"),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        song_id = response.json()["id"]

        state = self.client.get(f"/api/songs/{song_id}/lyrics/state").json()
        self.assertEqual([line["text"] for line in state["lines"]], ["副歌", "副歌", "尾声"])

        # 第二条“副歌”改到 6 秒，不能影响第一条与尾声
        patched = self.client.patch(
            f"/api/songs/{song_id}/lyrics/timing",
            json={"line_index": 1, "start_seconds": 6.0},
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        lines = patched.json()["lines"]
        self.assertEqual([line["text"] for line in lines], ["副歌", "副歌", "尾声"])
        self.assertEqual(lines[0]["start_seconds"], 1.0)
        self.assertEqual(lines[1]["start_seconds"], 6.0)
        self.assertEqual(lines[2]["start_seconds"], 9.0)


if __name__ == "__main__":
    unittest.main()
