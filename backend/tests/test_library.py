import json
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
        self.assertEqual(
            self.client.post(
                f"/api/generation/jobs/{job['id']}/cancel",
                headers={"Content-Type": "application/json"},
            ).json()["status"],
            "cancelled",
        )
        self.assertEqual(self.client.get(f"/api/songs/{job['song_id']}").json()["status"], "failed")

    def test_download_failed_song_exposes_retry_and_recovers(self):
        url = "https://cdn.myqcloud.com/a.mp3"
        self.fake.queries.append({"status": "SUCCESS", "results": [{"nodeId": "41", "url": url}]})
        job = self.jobs.create(job_body())
        self.jobs.run_once()  # 提交

        def fail_download(_url):
            raise RuntimeError("下载失败: SSL EOF（来源 cdn.myqcloud.com，已尝试 4 次）")

        self.fake.on_download = fail_download
        self.jobs.run_once()  # 下载失败

        song = self.client.get(f"/api/songs/{job.song_id}").json()
        self.assertEqual(song["status"], "failed")
        self.assertTrue(song["can_retry_download"])
        self.assertIn("下载失败", song["error"])

        retry = self.client.post(
            f"/api/songs/{job.song_id}/retry-download",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["status"], "running")

        # 只重试下载，不重新提交生成
        self.fake.on_download = None
        self.fake.queries.append({"status": "SUCCESS", "results": [{"nodeId": "41", "url": url}]})
        self.jobs.run_once()
        ready = self.client.get(f"/api/songs/{job.song_id}").json()
        self.assertEqual(ready["status"], "ready")
        self.assertFalse(ready["can_retry_download"])
        self.assertEqual(self.fake.submit_calls, 1)

    def test_retry_download_conflicts_for_healthy_song(self):
        job = self.create_ready_job()
        response = self.client.post(
            f"/api/songs/{job.song_id}/retry-download",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 409)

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

    def test_manual_lyric_timing_moves_line_start(self):
        job = self.create_ready_job()
        lrc = self.data_dir / "music" / job.song_id / "my song.lrc"
        lrc.write_text(
            "[00:01.00]line one\n[00:05.00]line two\n[00:09.00]line three\n",
            encoding="utf-8",
        )
        url = f"/api/songs/{job.song_id}/lyrics/timing"

        started = self.client.patch(url, json={"line_index": 0, "start_seconds": 0.5})
        self.assertEqual(started.status_code, 200, started.text)
        second = self.client.patch(url, json={"line_index": 1, "start_seconds": 3.0})
        self.assertEqual(second.status_code, 200, second.text)

        text = lrc.read_text(encoding="utf-8")
        self.assertIn("[00:00.50]line one", text)
        self.assertIn("[00:03.00]line two", text)
        self.assertIn("[00:09.00]line three", text)
        state = second.json()
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["lines"][0]["start_seconds"], 0.5)
        self.assertEqual(state["lines"][1]["start_seconds"], 3.0)
        self.assertEqual(self.client.get("/api/songs").json()[0]["lyrics_status"], "ready")

        overlap = self.client.patch(url, json={"line_index": 0, "start_seconds": 4})
        self.assertEqual(overlap.status_code, 400)
        self.assertIn("上一行与下一行", overlap.json()["detail"])
        obsolete = self.client.patch(url, json={"line_index": 0, "end_seconds": 3})
        self.assertEqual(obsolete.status_code, 422)
        missing = self.client.patch(url, json={"line_index": 9, "start_seconds": 1})
        self.assertEqual(missing.status_code, 400)

    def test_inverted_lyric_timestamps_are_repaired_on_edit(self):
        job = self.create_ready_job()
        lrc = self.data_dir / "music" / job.song_id / "my song.lrc"
        lrc.write_text(
            "[00:10.00]line one\n[00:12.00]line two\n[00:11.00]line three\n",
            encoding="utf-8",
        )
        response = self.client.patch(
            f"/api/songs/{job.song_id}/lyrics/timing",
            json={"line_index": 0, "start_seconds": 9},
        )
        self.assertEqual(response.status_code, 200, response.text)
        text = lrc.read_text(encoding="utf-8")
        self.assertIn("[00:09.00]line one", text)
        self.assertIn("[00:12.50]line three", text)
        starts = [line["start_seconds"] for line in response.json()["lines"]]
        self.assertEqual(starts, [9.0, 12.0, 12.5])

    def test_manual_lyric_text_edit_persists(self):
        job = self.create_ready_job()
        lrc = self.data_dir / "music" / job.song_id / "my song.lrc"
        lrc.write_text(
            "[00:01.00]line one\n[00:05.00]line two\n[00:09.00]line three\n",
            encoding="utf-8",
        )
        url = f"/api/songs/{job.song_id}/lyrics/text"

        saved = self.client.patch(url, json={"line_index": 1, "text": "  改过的第二行  "})
        self.assertEqual(saved.status_code, 200, saved.text)
        text = lrc.read_text(encoding="utf-8")
        self.assertIn("[00:05.00]改过的第二行", text)
        self.assertNotIn("line two", text)
        state = saved.json()
        self.assertEqual(state["lines"][1]["text"], "改过的第二行")
        self.assertEqual(state["lines"][1]["start_seconds"], 5.0)

        multiline = self.client.patch(url, json={"line_index": 0, "text": "a\nb"})
        self.assertEqual(multiline.status_code, 422)
        missing = self.client.patch(url, json={"line_index": 9, "text": "x"})
        self.assertEqual(missing.status_code, 400)

    def _seed_lrc_with_indexes(self, job):
        target = self.data_dir / "music" / job.song_id
        lrc = target / "my song.lrc"
        lrc.write_text(
            "[00:01.00]第一行\n[00:05.00]第二行\n[00:09.00]第三行\n",
            encoding="utf-8",
        )
        manifest_path = target / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["lyrics_status"] = "ready"
        manifest["lyrics"] = {
            "status": "ready",
            "updated_at": "2026-01-01T00:00:00Z",
            "lines": [
                {"start_seconds": 1.0, "text": "第一行"},
                {"start_seconds": 5.0, "text": "第二行"},
                {"start_seconds": 9.0, "text": "第三行"},
            ],
            "low_confidence_line_indexes": [1, 2],
            "stats": {"low_confidence_lines": [1, 2], "coverage": 0.5},
        }
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        return target, lrc

    def test_delete_lyric_line_only_changes_lrc(self):
        job = self.create_ready_job()
        target, lrc = self._seed_lrc_with_indexes(job)
        original = (target / "lyrics.txt").read_text(encoding="utf-8")

        resp = self.client.delete(
            f"/api/songs/{job.song_id}/lyrics/lines/1",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

        text = lrc.read_text(encoding="utf-8")
        self.assertNotIn("第二行", text)
        self.assertIn("第一行", text)
        self.assertIn("第三行", text)
        state = resp.json()
        self.assertEqual([line["text"] for line in state["lines"]], ["第一行", "第三行"])
        # 删除第 1 行后，原 [1,2] → 1 被移除，2 前移为 1
        self.assertEqual(state["low_confidence_line_indexes"], [1])
        # 原始歌词数据必须保持不变
        self.assertEqual((target / "lyrics.txt").read_text(encoding="utf-8"), original)

        self.assertEqual(
            self.client.delete(
                f"/api/songs/{job.song_id}/lyrics/lines/9",
                headers={"Content-Type": "application/json"},
            ).status_code,
            400,
        )

    def test_insert_lyric_line_cascades_and_keeps_original(self):
        job = self.create_ready_job()
        target, lrc = self._seed_lrc_with_indexes(job)
        original = (target / "lyrics.txt").read_text(encoding="utf-8")
        url = f"/api/songs/{job.song_id}/lyrics/lines"

        resp = self.client.post(url, json={"after_index": 0, "text": "插入句"})
        self.assertEqual(resp.status_code, 200, resp.text)
        state = resp.json()
        self.assertEqual(
            [line["text"] for line in state["lines"]],
            ["第一行", "插入句", "第二行", "第三行"],
        )
        starts = [line["start_seconds"] for line in state["lines"]]
        self.assertEqual(starts, [1.0, 1.5, 5.0, 9.0])
        # 在位置 1 插入后，原 [1,2] 整体后移 → [2,3]
        self.assertEqual(state["low_confidence_line_indexes"], [2, 3])
        text = lrc.read_text(encoding="utf-8")
        self.assertIn("[00:01.50]插入句", text)
        self.assertEqual((target / "lyrics.txt").read_text(encoding="utf-8"), original)

        head = self.client.post(url, json={"after_index": -1, "text": "开头句"})
        self.assertEqual(head.status_code, 200, head.text)
        head_state = head.json()
        self.assertEqual(
            [line["text"] for line in head_state["lines"]],
            ["开头句", "第一行", "插入句", "第二行", "第三行"],
        )
        self.assertEqual(head_state["lines"][0]["start_seconds"], 0.0)

        self.assertEqual(self.client.post(url, json={"after_index": 99, "text": "x"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"after_index": 0, "text": "  "}).status_code, 422)

    def test_delete_all_then_insert_restores_from_empty_lrc(self):
        job = self.create_ready_job()
        target, lrc = self._seed_lrc_with_indexes(job)
        original = (target / "lyrics.txt").read_text(encoding="utf-8")
        song_url = f"/api/songs/{job.song_id}/lyrics"

        for _ in range(3):
            resp = self.client.delete(
                f"{song_url}/lines/0",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(lrc.read_text(encoding="utf-8"), "")
        # GET /lyrics 返回 LRC 文本；空文件时也是 200，前端按文本解析为空列表
        empty = self.client.get(song_url)
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.text, "")

        restored = self.client.post(f"{song_url}/lines", json={"after_index": -1, "text": "新句"})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual([line["text"] for line in restored.json()["lines"]], ["新句"])
        # 原始歌词全程不变
        self.assertEqual((target / "lyrics.txt").read_text(encoding="utf-8"), original)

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

    def test_cors_allows_any_local_dev_port(self):
        for origin in ("http://127.0.0.1:5175", "http://localhost:5175"):
            with self.subTest(origin=origin):
                preflight = self.client.options(
                    "/api/generation/jobs",
                    headers={
                        "Origin": origin,
                        "Access-Control-Request-Method": "POST",
                    },
                )
                self.assertEqual(preflight.status_code, 200)
                self.assertEqual(preflight.headers["access-control-allow-origin"], origin)
                songs = self.client.get("/api/songs", headers={"Origin": origin})
                self.assertEqual(songs.status_code, 200)
                self.assertEqual(songs.headers["access-control-allow-origin"], origin)

    def test_multi_range_falls_back_to_full_file(self):
        job = self.create_ready_job()
        response = self.client.get(
            f"/api/songs/{job.song_id}/audio",
            headers={"Range": "bytes=0-1,3-4"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, MP3_FRAME)
        self.assertEqual(response.headers["Accept-Ranges"], "bytes")
        self.assertNotIn("Content-Range", response.headers)

    def test_failed_song_audio_reports_generation_failure(self):
        job = self.jobs.create(job_body(request_id="failed-audio"))
        self.jobs.run_once()
        self.fake.queries.append({"status": "FAILED", "error": "bad input"})
        self.jobs.run_once()
        self.assertEqual(self.jobs.get(job.id).status, "failed")

        response = self.client.get(f"/api/songs/{job.song_id}/audio")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "歌曲生成失败，无法播放")

    def test_delete_unknown_song_returns_404(self):
        response = self.client.delete(
            "/api/songs/unknown-song",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "歌曲不存在")

    def test_delete_reports_cloud_cancel_rejection_and_keeps_song(self):
        job = self.jobs.create(job_body(request_id="running-delete"))
        self.jobs.run_once()
        self.assertEqual(self.jobs.get(job.id).status, "running")
        self.fake.cancel_result = {"ok": False}

        response = self.client.delete(
            f"/api/songs/{job.song_id}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("删除失败", response.json()["detail"])
        self.assertEqual(self.jobs.get(job.id).status, "running")

    def test_delete_running_song_cancels_and_removes_tracking(self):
        job = self.jobs.create(job_body(request_id="running-delete-ok"))
        self.jobs.run_once()
        response = self.client.delete(
            f"/api/songs/{job.song_id}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.fake.cancel_calls, 1)
        self.assertEqual(self.jobs.list(), [])
        self.assertNotIn(job.song_id, [song["id"] for song in self.client.get("/api/songs").json()])


if __name__ == "__main__":
    unittest.main()
