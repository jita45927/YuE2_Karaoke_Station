import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app import aligner_bridge
from app.aligner_bridge import run_aligner
from app.alignment_service import LyricsAlignmentService
from app.archive import MusicArchive
from app.job_service import GenerationJobService
from app.lrc import (
    aggregate_words,
    detect_language,
    estimated_lines,
    instrumental_lines,
    parse_lrc,
    serialize_lrc,
)
from app.main import create_app
from app.models import GenerationJob, GenerationRequest
from app.settings_store import SettingsStore
from test_jobs import MP3_FRAME, FakeClient, job_body

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKER_PATH = PROJECT_ROOT / "aligner" / "align_worker.py"
SPEC = importlib.util.spec_from_file_location("karaoke_align_worker", WORKER_PATH)
assert SPEC and SPEC.loader
align_worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(align_worker)


def word(line, start, text="字", confidence=0.9):
    return {
        "line": line,
        "start": start,
        "end": start + 0.4,
        "word": text,
        "confidence": confidence,
    }


def payload(words, coverage=1.0, *, asr_chars=8, activity=None, low=None):
    return {
        "backend": {
            "separation": "demucs",
            "alignment": "faster_whisper_dp",
            "device": "cpu",
            "compute_type": "int8",
            "degraded": False,
        },
        "stats": {
            "lyric_chars": len(words),
            "asr_chars": asr_chars,
            "matched": round(len(words) * coverage),
            "coverage": coverage,
            "vocal_activity": activity if activity is not None else [0.5, 5.0],
            "low_confidence_lines": low or [],
        },
        "words": words,
    }


class LrcTextTests(unittest.TestCase):
    def test_first_valid_word_aggregates_real_lines_and_skips_sections(self):
        lyrics = "[Verse]\n第一行\n\nsecond line\n[Chorus]\n第三行"
        lines = aggregate_words(
            lyrics,
            [word(0, 1.5, "一"), word(0, 1.234, "第"), word(1, 4.0, "second"), word(2, 8.0, "第")],
        )
        self.assertEqual(
            serialize_lrc(lines),
            "[00:01.23]第一行\n[00:04.00]second line\n[00:08.00]第三行\n",
        )
        self.assertTrue(all(not line["estimated"] for line in lines))
        self.assertNotIn("Verse", serialize_lrc(lines))

    def test_missing_real_word_does_not_invent_a_line_time(self):
        self.assertEqual(serialize_lrc(aggregate_words("有词\n无时间", [word(0, 2.0)])), "[00:02.00]有词\n")

    def test_out_of_order_word_starts_are_pushed_forward(self):
        lines = aggregate_words("第一行\n第二行", [word(0, 5.0), word(1, 2.0)])
        self.assertEqual([line["start_seconds"] for line in lines], [5.0, 5.5])

    def test_unsung_tail_lines_are_removed(self):
        lines = aggregate_words(
            "第一行\n第二行\n第三行\n第四行",
            [
                word(0, 1.0),
                word(1, 2.0),
                word(2, 2.5, confidence=0.45),
                word(3, 2.9, confidence=0.3),
            ],
        )
        self.assertEqual([line["text"] for line in lines], ["第一行", "第二行", "第三行"])

    def test_low_confidence_line_in_middle_is_kept(self):
        lines = aggregate_words(
            "第一行\n第二行\n第三行",
            [word(0, 1.0), word(1, 2.0, confidence=0.3), word(2, 3.0)],
        )
        self.assertEqual([line["text"] for line in lines], ["第一行", "第二行", "第三行"])

    def test_interpolated_tail_lines_are_kept(self):
        lines = aggregate_words(
            "第一行\n第二行",
            [word(0, 1.0, confidence=0.45), word(1, 2.0, confidence=0.45)],
        )
        self.assertEqual([line["text"] for line in lines], ["第一行", "第二行"])

    def test_single_false_hit_in_tail_is_kept(self):
        words = [word(0, 1.0), word(1, 2.0), word(2, 3.0), word(3, 4.0)]
        words.extend(word(3, 4.1 + offset * 0.01, confidence=0.45) for offset in range(9))
        lines = aggregate_words("第一行\n第二行\n第三行\n第四行", words)
        self.assertEqual([line["text"] for line in lines], ["第一行", "第二行", "第三行", "第四行"])

    def test_line_start_uses_first_interpolated_unit(self):
        lines = aggregate_words(
            "第一行",
            [word(0, 1.0, confidence=0.45), word(0, 2.0, confidence=0.9)],
        )
        self.assertEqual(lines[0]["start_seconds"], 1.0)

    def test_estimated_and_instrumental_are_explicit(self):
        estimated = estimated_lines("甲\n乙", 10)
        self.assertEqual(serialize_lrc(estimated), "[00:00.00]【估算】甲\n[00:05.00]【估算】乙\n")
        self.assertTrue(all(line["estimated"] and line["confidence"] == 0 for line in estimated))
        self.assertEqual(serialize_lrc(instrumental_lines()), "[00:00.00]纯音乐，请欣赏\n")

    def test_parse_lrc_round_trip_and_estimation_flag(self):
        lines = parse_lrc("[00:01.00]第一行\n[00:05.50]【估算】第二行\n")
        self.assertEqual([line["estimated"] for line in lines], [False, True])
        self.assertEqual(
            serialize_lrc(lines), "[00:01.00]第一行\n[00:05.50]【估算】第二行\n"
        )

    def test_parse_lrc_rejects_bad_format_and_backwards_time(self):
        with self.assertRaisesRegex(ValueError, "合法"):
            parse_lrc("没有时间戳")
        with self.assertRaisesRegex(ValueError, "不早于"):
            parse_lrc("[00:05.00]后\n[00:01.00]前")
        with self.assertRaisesRegex(ValueError, "不能为空"):
            parse_lrc("   ")

    def test_detect_language_from_lyrics(self):
        self.assertEqual(detect_language("霧の社 私はまだここにいる"), "ja")
        self.assertEqual(detect_language("사랑해"), "ko")
        self.assertEqual(detect_language("夜空亮"), "zh")
        self.assertEqual(detect_language("hello world"), "en")

    def test_missing_python_environment_fails_without_downloading(self):
        with patch("app.aligner_bridge.find_aligner_python", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Python 3.11"):
                run_aligner("missing.mp3", "词", "vocals.wav", cache_dir="cache", log_path="align.log")

    def test_isolated_single_char_matches_are_ignored(self):
        matches = [(0, 0), (1, 1), (3, 7), (5, 8), (6, 9)]
        self.assertEqual(
            align_worker._anchored_matches(matches),
            [(0, 0), (1, 1), (5, 8), (6, 9)],
        )

    def test_worker_character_dp_handles_chinese_and_english_words(self):
        lyrics = "[Verse]\n夜空亮\nline one"
        parsed = align_worker.parse_lyrics(lyrics)
        recognized = [
            ("夜", 1.0, 1.2),
            ("空", 1.2, 1.4),
            ("亮", 1.4, 1.6),
            ("line", 2.0, 2.4),
            ("one", 2.4, 2.8),
        ]
        aligned = align_worker.align_to_lyrics(parsed, recognized)
        self.assertEqual(len(aligned), 5)
        self.assertTrue(all(item["confidence"] == 0.9 for item in aligned))
        self.assertEqual(aligned[0]["start"], 1.0)
        self.assertEqual(aligned[3]["start"], 2.0)
        self.assertEqual(aligned[-1]["line_text"], "line one")

    def test_activity_segments_merge_short_pauses_but_split_instrumental(self):
        short_pause = [True] * 5 + [False] * 5 + [True] * 5
        self.assertEqual(
            align_worker._merge_active_frames(short_pause, 0.1),
            [(0.0, 1.5)],
        )
        long_gap = [True] * 5 + [False] * 20 + [True] * 5
        self.assertEqual(
            align_worker._merge_active_frames(long_gap, 0.1),
            [(0.0, 0.5), (2.5, 3.0)],
        )

    def test_unmatched_units_are_placed_inside_sung_segments(self):
        lyrics = "春风吹\n夏雨落\n秋叶飞\n冬雪白"
        parsed = align_worker.parse_lyrics(lyrics)
        recognized = [
            ("春", 68.0, 68.4),
            ("风", 68.4, 68.8),
            ("吹", 68.8, 69.2),
            ("冬", 126.0, 126.4),
            ("雪", 126.4, 126.8),
            ("白", 126.8, 127.2),
        ]
        aligned = align_worker.align_to_lyrics(
            parsed,
            recognized,
            activity_start=68.0,
            activity_end=127.2,
            activity_segments=[(68.0, 96.0), (125.5, 127.2)],
        )
        summer = [item for item in aligned if item["line"] == 1]
        self.assertEqual(len(summer), 3)
        self.assertTrue(all(68.0 <= item["start"] <= 96.0 for item in summer))
        self.assertNotIn(True, [96.0 < item["start"] < 125.5 for item in summer])

    def test_hallucinated_words_in_long_instrumental_are_dropped(self):
        recognized = [
            ("春", 1.0, 1.3),
            ("风", 1.3, 1.6),
            ("夏", 6.0, 6.3),
            ("雨", 6.3, 6.6),
            ("夏", 22.0, 22.3),
            ("雨", 22.3, 22.6),
        ]
        filtered = align_worker.filter_silent_asr(
            recognized, [(1.0, 2.0), (22.0, 23.0)]
        )
        self.assertEqual(
            filtered,
            [recognized[0], recognized[1], recognized[4], recognized[5]],
        )

    def test_words_in_short_pause_are_not_filtered(self):
        recognized = [("夏", 3.0, 3.3)]
        self.assertEqual(
            align_worker.filter_silent_asr(recognized, [(1.0, 2.5), (3.5, 4.5)]),
            recognized,
        )

    def test_matched_word_inside_long_silence_moves_to_singing_start(self):
        parsed = align_worker.parse_lyrics("甲乙")
        recognized = [("甲", 1.0, 1.3), ("乙", 10.0, 10.3)]
        aligned = align_worker.align_to_lyrics(
            parsed,
            recognized,
            activity_start=1.0,
            activity_end=23.0,
            activity_segments=[(1.0, 2.0), (22.0, 23.0)],
        )
        second = [item for item in aligned if item["word"] == "乙"][0]
        self.assertGreaterEqual(second["start"], 22.0)

    def test_line_after_instrumental_does_not_start_before_singing(self):
        lyrics = "春风吹\n夏雨落"
        parsed = align_worker.parse_lyrics(lyrics)
        recognized = [
            ("春", 1.0, 1.3),
            ("风", 1.3, 1.6),
            ("吹", 1.6, 1.9),
            # 间奏里的幻觉歌词；真实演唱未被识别
            ("夏", 8.0, 8.3),
            ("雨", 8.3, 8.6),
            ("落", 8.6, 8.9),
        ]
        segments = [(1.0, 2.0), (30.0, 32.0)]
        filtered = align_worker.filter_silent_asr(recognized, segments)
        aligned = align_worker.align_to_lyrics(
            parsed,
            filtered,
            activity_start=1.0,
            activity_end=32.0,
            activity_segments=segments,
        )
        summer = [item for item in aligned if item["line"] == 1]
        self.assertEqual(len(summer), 3)
        self.assertTrue(all(item["start"] >= 30.0 for item in summer))

    def test_existing_demucs_checkpoint_skips_download(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint_dir = Path(temporary) / "hub" / "checkpoints"
            checkpoint_dir.mkdir(parents=True)
            checkpoint = checkpoint_dir / align_worker.DEMUCS_CHECKPOINT_NAME
            checkpoint.write_bytes(b"x" * align_worker.DEMUCS_CHECKPOINT_MIN_BYTES)
            with patch.dict("os.environ", {"TORCH_HOME": temporary}):
                with patch("urllib.request.urlopen", side_effect=AssertionError("不应联网")):
                    self.assertEqual(align_worker.ensure_demucs_model(), checkpoint)


class AlignmentServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.archive = MusicArchive(self.data_dir / "music")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def create_song(self, lyrics="line one\nline two", title="my: song?"):
        now = "2026-01-01T00:00:00Z"
        request = GenerationRequest(
            title=title,
            lyrics=lyrics,
            duration_seconds=30,
            steps=30,
            cfg=4.5,
            seed=1,
        )
        job = GenerationJob(
            id="job-1",
            song_id="song-1",
            status="succeeded",
            request=request,
            created_at=now,
            updated_at=now,
        )
        self.archive.store(job, MP3_FRAME)
        return job

    def service(self, runner):
        return LyricsAlignmentService(self.data_dir, runner=runner)

    def manifest(self):
        return self.archive.read_manifest(self.data_dir / "music" / "song-1")

    def test_real_words_save_same_stem_lrc_and_manifest(self):
        self.create_song()
        calls = []

        def runner(*args, **kwargs):
            calls.append((args, kwargs))
            return payload([word(0, 1.0, "line"), word(1, 3.0, "line")])

        service = self.service(runner)
        service.enqueue("song-1")
        self.assertTrue(service.run_once())
        target = self.data_dir / "music" / "song-1"
        self.assertEqual(
            (target / "my song.lrc").read_text(encoding="utf-8"),
            "[00:01.00]line one\n[00:03.00]line two\n",
        )
        manifest = self.manifest()
        self.assertEqual(manifest["lyrics_status"], "ready")
        self.assertEqual(manifest["lyrics"]["stats"]["coverage"], 1.0)
        self.assertEqual(manifest["lyrics"]["backend"]["compute_type"], "int8")
        self.assertIn("lrc", {item["role"] for item in manifest["files"]})
        self.assertTrue((target / "alignment.json").is_file())
        self.assertEqual(calls[0][1]["cache_dir"], self.data_dir / "cache")
        self.assertFalse(list(target.glob("*.tmp")))
        service.close()

    def test_alignment_uses_selected_model_directory(self):
        self.create_song(lyrics="hello world")
        model_dir = self.data_dir / "models" / "faster-whisper-medium"
        model_dir.mkdir(parents=True)
        (model_dir / "model.bin").write_bytes(b"x")
        calls = []

        def runner(*args, **kwargs):
            calls.append(kwargs)
            return payload([word(0, 1.0, "hello")])

        alignment = LyricsAlignmentService(
            self.data_dir,
            runner=runner,
            model_provider=lambda: "medium",
        )
        alignment.enqueue("song-1")
        self.assertTrue(alignment.run_once())
        self.assertEqual(calls[0]["model"], str(model_dir))
        alignment.close()

    def test_missing_selected_model_waits_instead_of_falling_back(self):
        self.create_song(lyrics="hello world")
        gate = {"ready": False}
        calls = []

        def runner(*args, **kwargs):
            calls.append(kwargs)
            return payload([word(0, 1.0, "hello")])

        alignment = LyricsAlignmentService(
            self.data_dir,
            runner=runner,
            readiness_gate=lambda: gate["ready"],
            model_provider=lambda: "medium",
        )
        alignment.enqueue("song-1")

        # 环境已就绪但指定模型还没下载：不能失败，也不能回退旧模型，保持排队
        gate["ready"] = True
        self.assertTrue(alignment.run_once())
        self.assertEqual(calls, [])
        self.assertEqual(self.manifest()["lyrics_status"], "processing")
        self.assertEqual(len(alignment._queue), 1)

        # 指定模型下载完成后再跑，必须使用新模型目录
        model_dir = self.data_dir / "models" / "faster-whisper-medium"
        model_dir.mkdir(parents=True)
        (model_dir / "model.bin").write_bytes(b"x")
        self.assertTrue(alignment.run_once())
        self.assertEqual(calls[0]["model"], str(model_dir))
        self.assertEqual(self.manifest()["lyrics_status"], "ready")
        alignment.close()

    def test_alignment_passes_language_detected_from_lyrics(self):
        self.create_song(lyrics="霧の社\n私はまだここにいる")
        calls = []

        def runner(*args, **kwargs):
            calls.append(kwargs)
            return payload([word(0, 1.0, "霧"), word(1, 3.0, "私")])

        service = self.service(runner)
        service.enqueue("song-1")
        self.assertTrue(service.run_once())
        self.assertEqual(calls[0]["language"], "ja")
        service.close()

    def test_retry_requeues_failed_lyrics_without_touching_audio(self):
        self.create_song()
        self.archive.record_lyrics("song-1", "failed", updated_at="2026-01-01T00:00:00Z", error="模型下载卡住")
        audio = self.data_dir / "music" / "song-1" / "my song.mp3"
        before = audio.read_bytes()

        service = self.service(lambda *args, **kwargs: payload([word(0, 1.0, "line")]))
        self.assertTrue(service.retry("song-1"))
        self.assertEqual(self.manifest()["lyrics_status"], "pending")
        self.assertTrue(service.run_once())
        self.assertEqual(self.manifest()["lyrics_status"], "ready")
        self.assertEqual(audio.read_bytes(), before)
        service.close()

    def test_retry_while_queued_keeps_existing_alignment(self):
        self.create_song()
        self.archive.record_lyrics(
            "song-1",
            "ready",
            updated_at="2026-01-01T00:00:00Z",
            lines=[{"start_seconds": 1.0, "text": "line one", "estimated": False, "confidence": 0.9}],
        )
        service = self.service(lambda *args, **kwargs: payload([]))
        self.assertTrue(service.enqueue("song-1"))

        self.assertFalse(service.retry("song-1"))
        manifest = self.manifest()
        self.assertEqual(manifest["lyrics_status"], "ready")
        self.assertEqual(len(manifest["lyrics"]["lines"]), 1)
        service.close()

    def test_retry_while_processing_is_ignored(self):
        self.create_song()
        self.archive.record_lyrics("song-1", "processing", updated_at="2026-01-01T00:00:00Z")
        service = self.service(lambda *args, **kwargs: payload([]))

        self.assertFalse(service.retry("song-1"))
        self.assertEqual(self.manifest()["lyrics_status"], "processing")
        service.close()

    def test_low_coverage_is_marked_estimated_with_low_confidence_lines(self):
        self.create_song()
        service = self.service(lambda *args, **kwargs: payload(
            [word(0, 1.0, confidence=0.3)], coverage=0.2, low=[0]
        ))
        service.enqueue("song-1")
        service.run_once()
        manifest = self.manifest()
        self.assertEqual(manifest["lyrics_status"], "estimated")
        self.assertEqual(manifest["lyrics"]["low_confidence_line_indexes"], [0])
        self.assertIn("覆盖率仅 20.0%", manifest["lyrics"]["error"])
        lrc = (self.data_dir / "music" / "song-1" / "my song.lrc").read_text(encoding="utf-8")
        self.assertIn("【估算】line one", lrc)
        service.close()

    def test_dependency_failure_is_real_and_does_not_create_lrc(self):
        self.create_song()

        def unavailable(*args, **kwargs):
            raise RuntimeError("faster-whisper model missing")

        service = self.service(unavailable)
        service.enqueue("song-1")
        service.run_once()
        manifest = self.manifest()
        self.assertEqual(manifest["lyrics_status"], "failed")
        self.assertIn("model missing", manifest["lyrics"]["error"])
        self.assertFalse((self.data_dir / "music" / "song-1" / "my song.lrc").exists())
        service.close()

    def test_no_singable_text_skips_worker_and_saves_instrumental(self):
        self.create_song("[Instrumental]\n---")
        called = False

        def runner(*args, **kwargs):
            nonlocal called
            called = True
            return payload([])

        service = self.service(runner)
        service.enqueue("song-1")
        service.run_once()
        self.assertFalse(called)
        self.assertEqual(self.manifest()["lyrics_status"], "instrumental")
        self.assertIn(
            "纯音乐",
            (self.data_dir / "music" / "song-1" / "my song.lrc").read_text(encoding="utf-8"),
        )
        service.close()

    def test_no_asr_or_vocal_activity_is_instrumental(self):
        self.create_song()
        service = self.service(lambda *args, **kwargs: payload(
            [], coverage=0, asr_chars=0, activity=[0.0, 0.0]
        ))
        service.enqueue("song-1")
        service.run_once()
        self.assertEqual(self.manifest()["lyrics_status"], "instrumental")
        service.close()

    def test_atomic_lrc_failure_preserves_previous_file(self):
        self.create_song()
        target = self.data_dir / "music" / "song-1"
        lrc = target / "my song.lrc"
        lrc.write_text("previous\n", encoding="utf-8")
        service = self.service(lambda *args, **kwargs: payload([word(0, 1.0), word(1, 2.0)]))
        service.enqueue("song-1")
        real_replace = __import__("os").replace

        def fail_lrc(source, destination):
            if Path(destination).suffix == ".lrc":
                raise OSError("simulated")
            return real_replace(source, destination)

        with patch("app.archive.os.replace", side_effect=fail_lrc):
            service.run_once()
        self.assertEqual(lrc.read_text(encoding="utf-8"), "previous\n")
        self.assertEqual(self.manifest()["lyrics_status"], "failed")
        self.assertFalse(list(target.glob("*.tmp")))
        service.close()

    def test_cuda_failure_falls_back_to_cpu_once(self):
        self.create_song()
        devices = []

        def runner(*args, **kwargs):
            devices.append(kwargs["device"])
            if kwargs["device"] == "cuda":
                raise RuntimeError("CUDA out of memory")
            return payload([word(0, 1.0, "line"), word(1, 3.0, "line")])

        service = LyricsAlignmentService(
            self.data_dir,
            runner=runner,
            device_provider=lambda: "cuda",
        )
        service.enqueue("song-1")
        service.run_once()
        self.assertEqual(devices, ["cuda", "cpu"])
        manifest = self.manifest()
        self.assertEqual(manifest["lyrics_status"], "ready")
        self.assertTrue(manifest["lyrics"]["backend"]["degraded"])
        service.close()

    def test_cpu_failure_does_not_retry(self):
        self.create_song()
        devices = []

        def runner(*args, **kwargs):
            devices.append(kwargs["device"])
            raise RuntimeError("cpu failure")

        service = LyricsAlignmentService(self.data_dir, runner=runner)
        service.enqueue("song-1")
        service.run_once()
        self.assertEqual(devices, ["cpu"])
        self.assertEqual(self.manifest()["lyrics_status"], "failed")
        service.close()

    def test_readiness_gate_keeps_song_pending_without_calling_aligner(self):
        self.create_song()
        ready = False
        runner_called = False

        def runner(*_args, **_kwargs):
            nonlocal runner_called
            runner_called = True
            return payload([word(0, 1.0, "line"), word(1, 3.0, "line")])

        service = LyricsAlignmentService(
            self.data_dir,
            runner=runner,
            readiness_gate=lambda: ready,
        )
        service.enqueue("song-1")
        self.assertFalse(service.run_once())
        self.assertEqual(self.manifest()["lyrics_status"], "pending")
        self.assertIn("song-1", service._queued)
        self.assertFalse(runner_called)

        ready = True
        self.assertTrue(service.run_once())
        self.assertEqual(self.manifest()["lyrics_status"], "ready")
        self.assertTrue(runner_called)
        service.close()

    def test_generation_success_queues_after_audio_is_ready_and_api_exposes_state(self):
        fake = FakeClient()
        fake.queries.append({
            "status": "SUCCESS",
            "results": [{"nodeId": "41", "url": "https://cdn.myqcloud.com/a.mp3"}],
        })
        jobs = GenerationJobService(self.data_dir, SettingsStore(self.data_dir / "settings.json"), fake, poll_interval=0)
        alignment = self.service(lambda *args, **kwargs: payload([word(0, 1.0), word(1, 2.0)]))
        app = create_app(
            SettingsStore(self.data_dir / "settings.json"),
            data_dir=self.data_dir,
            job_service=jobs,
            alignment_service=alignment,
        )
        client = TestClient(app)
        job = jobs.create(job_body())
        jobs.run_once()
        jobs.run_once()
        self.assertEqual(jobs.get(job.id).status, "succeeded")
        self.assertIn(job.song_id, alignment._queued)
        alignment.run_once()
        state = client.get(f"/api/songs/{job.song_id}/lyrics/state")
        self.assertEqual(state.status_code, 200)
        self.assertEqual(state.json()["status"], "ready")
        self.assertEqual(state.json()["stats"]["coverage"], 1.0)
        self.assertEqual(len(state.json()["lines"]), 2)
        self.assertEqual(client.get(f"/api/songs/{job.song_id}/lyrics").status_code, 200)
        client.close()
        jobs.close()
        alignment.close()


class AlignerBridgeShutdownTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.audio = self.root / "song.mp3"
        self.audio.write_bytes(MP3_FRAME)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def run_worker(self):
        return run_aligner(
            self.audio,
            "line one",
            self.root / "vocals.wav",
            cache_dir=self.root / "cache",
            log_path=self.root / "align.log",
            timeout=30,
        )

    def test_timeout_terminates_worker_tree(self):
        process = MagicMock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("cmd", 30)
        with (
            patch("app.aligner_bridge.find_aligner_python", return_value="python"),
            patch("app.aligner_bridge.subprocess.Popen", return_value=process),
            patch("app.aligner_bridge.subprocess.run"),
        ):
            with self.assertRaisesRegex(RuntimeError, "超时"):
                self.run_worker()
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertIsNone(aligner_bridge._PROCESS)

    def test_close_terminates_active_worker_process(self):
        finished = threading.Event()

        class BlockingProcess:
            pid = 4242

            def poll(self):
                return 0 if finished.is_set() else None

            def terminate(self):
                finished.set()

            def kill(self):
                finished.set()

            def wait(self, timeout=None):
                if not finished.wait(timeout=timeout or 10):
                    raise subprocess.TimeoutExpired("cmd", timeout)
                return 0

        process = BlockingProcess()
        errors = []

        def target():
            try:
                self.run_worker()
            except Exception as exc:  # worker 被杀后缺少结果文件属于预期失败
                errors.append(exc)

        with (
            patch("app.aligner_bridge.find_aligner_python", return_value="python"),
            patch("app.aligner_bridge.subprocess.Popen", return_value=process),
            patch("app.aligner_bridge.subprocess.run"),
        ):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            try:
                for _ in range(200):
                    if aligner_bridge._PROCESS is process:
                        break
                    time.sleep(0.01)
                self.assertIs(aligner_bridge._PROCESS, process)
                LyricsAlignmentService(self.root / "data").close()
                thread.join(timeout=5)
            finally:
                finished.set()
                thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsNone(aligner_bridge._PROCESS)


class AlignmentDeviceApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.store = SettingsStore(self.data_dir / "settings.json")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_defaults_to_cpu_when_cuda_unavailable_and_rejects_cuda(self):
        with patch("app.main.cuda_available", return_value=False):
            client = TestClient(create_app(self.store, data_dir=self.data_dir))
            state = client.get("/api/alignment/device")
            self.assertEqual(
                state.json(),
                {"cuda_available": False, "device": "cpu", "preference": "auto"},
            )
            rejected = client.put("/api/alignment/device", json={"device": "cuda"})
            self.assertEqual(rejected.status_code, 409)
            self.assertIn("CUDA", rejected.json()["detail"])
            accepted = client.put("/api/alignment/device", json={"device": "cpu"})
            self.assertEqual(accepted.status_code, 200)
            self.assertEqual(self.store.alignment_device(), "cpu")
            client.close()

    def test_defaults_to_cuda_when_available_and_persists_choice(self):
        with patch("app.main.cuda_available", return_value=True):
            client = TestClient(create_app(self.store, data_dir=self.data_dir))
            state = client.get("/api/alignment/device").json()
            self.assertEqual(state["device"], "cuda")
            self.assertEqual(state["preference"], "auto")
            saved = client.put("/api/alignment/device", json={"device": "cuda"})
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.json()["preference"], "cuda")
            self.assertEqual(self.store.alignment_device(), "cuda")
            client.close()


class AlignerCandidateDiscoveryTests(unittest.TestCase):
    def setUp(self):
        aligner_bridge.find_aligner_python.cache_clear()

    def tearDown(self):
        aligner_bridge.find_aligner_python.cache_clear()

    def test_candidates_include_env_value_and_are_deduplicated(self):
        configured = r"C:\Python311\python.exe"  # 同时出现在内置候选中，用于验证去重
        completed = MagicMock(returncode=0)
        completed.stdout = ""
        with (
            patch.dict("os.environ", {"KARAOKE_ALIGNER_PYTHON": configured}),
            patch("app.aligner_bridge.shutil.which", return_value=r"C:\Tools\python.exe"),
            patch("app.aligner_bridge.subprocess.run", return_value=completed),
        ):
            candidates = aligner_bridge._candidates()
        self.assertIn(configured, candidates)
        self.assertEqual(candidates.count(configured), 1)
        self.assertEqual(len(candidates), len(set(candidates)))

    def test_py_launcher_result_is_added(self):
        executable = r"C:\Program Files\Python311\python.exe"
        completed = MagicMock(returncode=0)
        completed.stdout = f'"{executable}"\n'
        with (
            patch.dict("os.environ", {"KARAOKE_ALIGNER_PYTHON": ""}),
            patch("app.aligner_bridge._is_windows", return_value=True),
            patch("app.aligner_bridge.shutil.which", return_value=None),
            patch("app.aligner_bridge.subprocess.run", return_value=completed) as runner,
        ):
            candidates = aligner_bridge._candidates()
        self.assertIn(executable, candidates)
        self.assertEqual(
            runner.call_args.args[0],
            ["py", "-3.11", "-c", "import sys;print(sys.executable)"],
        )
        self.assertEqual(runner.call_args.kwargs["timeout"], 20)

    def test_probe_failure_is_ignored(self):
        with (
            patch.dict("os.environ", {"KARAOKE_ALIGNER_PYTHON": ""}),
            patch("app.aligner_bridge._is_windows", return_value=True),
            patch("app.aligner_bridge.shutil.which", return_value=None),
            patch("app.aligner_bridge.subprocess.run", side_effect=OSError("py missing")),
        ):
            candidates = aligner_bridge._candidates()
        self.assertIsInstance(candidates, list)


class ClipTimestampsTests(unittest.TestCase):
    def test_empty_ranges_returns_empty_list(self) -> None:
        # faster-whisper 1.2.1 不能接收 None，否则短视频对齐会崩溃
        self.assertEqual(align_worker.clip_timestamps_arg([]), [])

    def test_ranges_are_joined(self) -> None:
        self.assertEqual(
            align_worker.clip_timestamps_arg([(0.0, 30.0), (28.0, 45.0)]),
            "0.0,30.0,28.0,45.0",
        )


if __name__ == "__main__":
    unittest.main()
