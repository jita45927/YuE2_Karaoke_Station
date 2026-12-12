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
    Yue2Engine,
    _parse_multipart,
    model_files,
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


class EngineLaunchArgsTests(unittest.TestCase):
    def _engine(self, model_dir: Path) -> Yue2Engine:
        engine_dir = Path(self._temporary.name) / "engine"
        engine_dir.mkdir(parents=True, exist_ok=True)
        (engine_dir / "yue-server.exe").write_bytes(b"stub")
        return Yue2Engine(
            model_dir,
            engine_dir=engine_dir,
            base_url="http://127.0.0.1:8099",
        )

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_ascii_model_dir_passes_absolute_paths(self) -> None:
        model_dir = Path(self._temporary.name) / "models"
        model_dir.mkdir()
        args, cwd = self._engine(model_dir)._engine_args()
        self.assertEqual(cwd, (Path(self._temporary.name) / "engine").resolve())
        self.assertEqual(args[2], str(model_dir.resolve() / "YuE2-3B-Q8_0.gguf"))

    def test_non_ascii_model_dir_uses_relative_names(self) -> None:
        model_dir = Path(self._temporary.name) / "资料" / "yue2"
        model_dir.mkdir(parents=True)
        args, cwd = self._engine(model_dir)._engine_args()
        self.assertEqual(cwd, model_dir.resolve())
        self.assertEqual(args[2], "YuE2-3B-Q8_0.gguf")
        self.assertEqual(args[4], "YuE2-Vae-F32.gguf")

    def test_context_leaves_room_for_full_cot_and_300s_budget(self) -> None:
        """完整 CoT 评分(最多 4096) + 300 秒预算(9000) + 提示前缀必须放得下。"""
        model_dir = Path(self._temporary.name) / "models"
        model_dir.mkdir()
        args, _ = self._engine(model_dir)._engine_args()
        index = args.index("--max-seq")
        max_seq = int(args[index + 1])
        self.assertGreaterEqual(max_seq, 4096 + 9000 + 1024)

    def test_selected_variant_changes_model_file(self) -> None:
        model_dir = Path(self._temporary.name) / "variant-models"
        model_dir.mkdir()
        engine = self._engine(model_dir)
        engine.set_variant("q6_k")
        args, _ = engine._engine_args()
        self.assertEqual(args[2], str(model_dir.resolve() / "YuE2-3B-Q6_K.gguf"))
        self.assertEqual(args[4], str(model_dir.resolve() / "YuE2-Vae-F32.gguf"))

    def test_snapshot_lists_all_variants(self) -> None:
        model_dir = Path(self._temporary.name) / "snapshot-models"
        model_dir.mkdir()
        snapshot = self._engine(model_dir).snapshot()
        self.assertEqual(snapshot["variant"], "q8_0")
        self.assertEqual(
            [variant["id"] for variant in snapshot["variants"]],
            ["q5_k_m", "q6_k", "q8_0"],
        )
        self.assertTrue(all(variant["downloaded"] is False for variant in snapshot["variants"]))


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

    def test_variant_files_follow_selection(self) -> None:
        self.assertEqual(model_files("q5_k_m")[0], ("YuE2-3B-Q5_K_M.gguf", 2622936832))
        # 未知规格回退到默认 Q8_0，避免旧配置导致启动失败
        self.assertEqual(model_files("q4_0")[0][0], "YuE2-3B-Q8_0.gguf")

    def test_set_variant_resets_download_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            downloader = ModelDownloader(Path(temporary), variant="q6_k")
            self.assertEqual(downloader.snapshot()["variant"], "q6_k")
            snapshot = downloader.set_variant("q5_k_m")
            self.assertEqual(snapshot["variant"], "q5_k_m")
            self.assertEqual(
                [item["name"] for item in snapshot["files"]],
                ["YuE2-3B-Q5_K_M.gguf", "YuE2-Vae-F32.gguf"],
            )
            self.assertEqual(snapshot["total_bytes"], 2622936832 + 530497344)


class FakeLocalEngine:
    def __init__(self) -> None:
        self.ready = True
        self.submit_calls = 0
        self.status_calls = 0
        self.cancel_calls = 0
        self.audio = MP3

    def models_ready(self) -> bool:
        return self.ready

    def log_size(self) -> int:
        return 0

    def read_log_since(self, offset: int) -> tuple[str, int]:
        return "", offset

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
        created_logs = self.service.logs.tail(job.id)["lines"]
        self.assertTrue(any("任务已创建" in line and "本机 YuE2" in line for line in created_logs))

        self.service.run_once()
        self.assertEqual(self.local.submit_calls, 1)
        running = self.service.get(job.id)
        self.assertEqual(running.status, "running")
        self.assertEqual(running.provider_task_id, "local-task")
        submitted_logs = self.service.logs.tail(job.id)["lines"]
        self.assertTrue(any("已提交本地引擎" in line for line in submitted_logs))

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


class CurrentDeviceTests(unittest.TestCase):
    def test_reads_last_backend_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = root / "engine.log"
            log.write_text(
                "[Load] KV backend: Vulkan0 (CPU threads: 6)\n"
                "[Load] KV backend: CUDA0 (CPU threads: 6)\n",
                encoding="utf-8",
            )
            engine = Yue2Engine(root / "models", log_path=log)
            self.assertEqual(engine.current_device(), "CUDA0")

    def test_missing_log_or_backend_line_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            engine = Yue2Engine(root / "models", log_path=root / "missing.log")
            self.assertIsNone(engine.current_device())
            log = root / "engine.log"
            log.write_text("[Server] Listening on 127.0.0.1:8087\n", encoding="utf-8")
            engine = Yue2Engine(root / "models", log_path=log)
            self.assertIsNone(engine.current_device())
