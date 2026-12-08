import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.alignment_service import LyricsAlignmentService
from app.job_service import GenerationJobService
from app.main import create_app
from app.settings_store import SettingsStore
from test_jobs import MP3_FRAME, FakeClient


class AuditBatchC2Tests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.settings = SettingsStore(self.data_dir / "settings.json")
        self.fake = FakeClient()
        self.jobs = GenerationJobService(self.data_dir, self.settings, self.fake, poll_interval=0)
        self.app = create_app(
            self.settings,
            data_dir=self.data_dir,
            job_service=self.jobs,
        )
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        self.jobs.close()
        self.temporary_directory.cleanup()

    def _import_song(self, *, title: str | None = None, lrc: bytes | None = None):
        data = {} if title is None else {"title": title}
        files = {"audio": ("源文件.mp3", MP3_FRAME, "audio/mpeg")}
        if lrc is not None:
            files["lrc"] = ("source.lrc", lrc, "text/plain")
        response = self.client.post("/api/songs/import", data=data, files=files)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_custom_title_import_has_no_double_extension(self):
        song = self._import_song(title="自定义歌名")
        self.assertEqual(song["title"], "自定义歌名")

        target = self.data_dir / "music" / song["id"]
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["title"], "自定义歌名")
        self.assertEqual(manifest["audio"], "自定义歌名.mp3")
        self.assertTrue((target / "自定义歌名.mp3").is_file())
        self.assertEqual(list(target.glob("*.mp3.mp3")), [])

    def test_title_ending_with_mp3_is_stripped(self):
        song = self._import_song(title="带扩展名.mp3")
        self.assertEqual(song["title"], "带扩展名")
        target = self.data_dir / "music" / song["id"]
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["audio"], "带扩展名.mp3")

    def test_gbk_lrc_is_editable_and_rewritten_as_utf8(self):
        lrc_text = "[00:01.00]中文歌词\n"
        song = self._import_song(title="编码测试", lrc=lrc_text.encode("utf-8"))
        target = self.data_dir / "music" / song["id"]
        lrc_path = target / "编码测试.lrc"
        self.assertTrue(lrc_path.is_file())

        lrc_path.write_bytes(lrc_text.encode("gbk"))

        response = self.client.patch(
            f"/api/songs/{song['id']}/lyrics/timing",
            json={"line_index": 0, "start_seconds": 0.5},
        )
        self.assertEqual(response.status_code, 200, response.text)

        rewritten = lrc_path.read_bytes().decode("utf-8")
        self.assertIn("[00:00.50]中文歌词", rewritten)
        self.assertEqual(response.json()["lines"][0]["start_seconds"], 0.5)

    def test_deleting_tombstone_hides_song_from_list(self):
        song_id = "tombstone01"
        target = self.data_dir / "music" / song_id
        target.mkdir(parents=True)
        (target / "tombstone01.mp3").write_bytes(MP3_FRAME)
        manifest = {
            "version": 1,
            "id": song_id,
            "title": "墓碑歌曲",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "status": "ready",
            "lyrics_status": "missing",
            "audio": "tombstone01.mp3",
            "files": [],
        }
        (target / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        (target / ".deleting").write_bytes(b"")

        hidden = [song["id"] for song in self.client.get("/api/songs").json()]
        self.assertNotIn(song_id, hidden)

        (target / ".deleting").unlink()
        visible = [song["id"] for song in self.client.get("/api/songs").json()]
        self.assertIn(song_id, visible)

    def test_delete_removes_directory_and_listing(self):
        song = self._import_song(title="待删除")
        target = self.data_dir / "music" / song["id"]
        self.assertTrue(target.is_dir())

        response = self.client.delete(
            f"/api/songs/{song['id']}", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(target.exists())
        self.assertNotIn(song["id"], [item["id"] for item in self.client.get("/api/songs").json()])

    def test_forget_drops_queued_alignment(self):
        alignment = LyricsAlignmentService(self.data_dir)
        song_id = "forget01"
        self.assertTrue(alignment.enqueue(song_id))
        self.assertIn(song_id, alignment._queued)

        self.assertTrue(alignment.forget(song_id))
        self.assertNotIn(song_id, alignment._queued)
        self.assertTrue(alignment.wait_until_idle(timeout=1.0))
        # 队列已空：下一轮不会处理任何歌曲
        self.assertFalse(alignment.run_once())


if __name__ == "__main__":
    unittest.main()
