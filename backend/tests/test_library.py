import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.job_service import GenerationJobService
from app.library import SongLibrary
from app.main import create_app
from app.settings_store import SettingsStore
from test_jobs import MP3_FRAME, FakeClient, job_body


class LibraryApiTests(unittest.TestCase):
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

    def create_ready_job(self):
        self.fake.queries.append(
            {
                "status": "SUCCESS",
                "results": [{"nodeId": "41", "url": "https://cdn.myqcloud.com/a.mp3"}],
            }
        )
        job = self.jobs.create(job_body())
        self.jobs.run_once()
        self.jobs.run_once()
        return job

    def test_job_api_and_unified_song_states(self):
        response = self.client.post("/api/generation/jobs", json=job_body().model_dump())
        self.assertEqual(response.status_code, 200)
        job = response.json()
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["provider_task_id"])
        duplicate = self.client.post("/api/generation/jobs", json=job_body().model_dump())
        self.assertEqual(duplicate.json()["id"], job["id"])
        self.assertEqual(self.client.get(f"/api/generation/jobs/{job['id']}").json()["song_id"], job["song_id"])
        self.assertEqual(len(self.client.get("/api/generation/jobs").json()), 1)

        songs = self.client.get("/api/songs").json()
        self.assertEqual(songs[0]["status"], "generating")
        self.assertIsNone(songs[0]["audio_url"])
        pending_lyrics = self.client.get(f"/api/songs/{job['song_id']}/lyrics")
        self.assertEqual(pending_lyrics.status_code, 404)
        self.assertEqual(pending_lyrics.json()["lyrics_status"], "pending")
        self.assertEqual(self.client.post(f"/api/generation/jobs/{job['id']}/cancel").json()["status"], "cancelled")
        self.assertEqual(self.client.get(f"/api/songs/{job['song_id']}").json()["status"], "failed")

    def test_ready_song_lyrics_pending_and_range(self):
        job = self.create_ready_job()
        song = self.client.get(f"/api/songs/{job.song_id}").json()
        self.assertEqual(song["status"], "ready")
        self.assertEqual(song["lyrics_status"], "pending")
        self.assertIsNone(song["lyrics_url"])
        self.assertAlmostEqual(song["duration_seconds"], 1152 / 44100, places=5)
        self.assertEqual(self.client.get("/api/songs").json()[0]["id"], job.song_id)

        lyrics = self.client.get(f"/api/songs/{job.song_id}/lyrics")
        self.assertEqual(lyrics.status_code, 404)
        self.assertNotIn("line one", lyrics.text)

        audio_url = f"/api/songs/{job.song_id}/audio"
        full = self.client.get(audio_url)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.headers["Accept-Ranges"], "bytes")
        partial = self.client.get(audio_url, headers={"Range": "bytes=2-5"})
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, MP3_FRAME[2:6])
        self.assertEqual(partial.headers["Content-Range"], f"bytes 2-5/{len(MP3_FRAME)}")
        suffix = self.client.get(audio_url, headers={"Range": "bytes=-4"})
        self.assertEqual(suffix.content, MP3_FRAME[-4:])
        invalid = self.client.get(audio_url, headers={"Range": "bytes=9999-"})
        self.assertEqual(invalid.status_code, 416)
        self.assertEqual(invalid.headers["Content-Range"], f"bytes */{len(MP3_FRAME)}")

    def test_real_lrc_is_served_only_when_same_stem_exists(self):
        job = self.create_ready_job()
        audio = self.data_dir / "music" / job.song_id / "my song.mp3"
        audio.with_suffix(".lrc").write_text("[00:00.00]line one\n", encoding="utf-8")
        response = self.client.get(f"/api/songs/{job.song_id}/lyrics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("[00:00.00]", response.text)
        song = self.client.get(f"/api/songs/{job.song_id}").json()
        self.assertEqual(song["lyrics_status"], "ready")
        self.assertEqual(song["lyrics_url"], f"/api/songs/{job.song_id}/lyrics")

    def test_path_traversal_and_manifest_audio_escape_are_blocked(self):
        job = self.create_ready_job()
        for song_id in ("../settings", "..\\settings", ".hidden", "a/b"):
            with self.subTest(song_id=song_id):
                with self.assertRaisesRegex(Exception, "非法歌曲 id"):
                    SongLibrary(self.data_dir, self.jobs).get(song_id)
        response = self.client.get("/api/songs/%2E%2E%2Fsettings/audio")
        self.assertIn(response.status_code, (400, 404))
        self.assertNotEqual(response.content, self.settings.path.read_bytes() if self.settings.path.exists() else b"")

        manifest_path = self.data_dir / "music" / job.song_id / "manifest.json"
        manifest = manifest_path.read_text(encoding="utf-8").replace('"audio": "my song.mp3"', '"audio": "../settings.json"')
        manifest_path.write_text(manifest, encoding="utf-8")
        self.assertEqual(self.client.get(f"/api/songs/{job.song_id}/audio").status_code, 409)

    def test_cors_allows_generation_post(self):
        response = self.client.options(
            "/api/generation/jobs",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("POST", response.headers["access-control-allow-methods"])


if __name__ == "__main__":
    unittest.main()
