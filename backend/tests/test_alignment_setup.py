import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.alignment_setup import (
    HF_ENDPOINTS,
    PYPI_URLS,
    PYTHON_URLS,
    TORCH_URLS,
    WHISPER_MODELS,
    AlignmentSetupService,
    SetupError,
)
from app.main import create_app


class FakeResponse:
    def __init__(self, chunks, length=None):
        self.chunks = list(chunks)
        self.headers = {} if length is None else {"Content-Length": str(length)}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _size):
        return self.chunks.pop(0) if self.chunks else b""


class FakeBodyResponse:
    """支持无参 read()（JSON 列表）和按块 read(size)（文件内容）的假响应。"""

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        if size is None or size < 0:
            chunk, self.body = self.body, b""
            return chunk
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk


class AlignmentSetupTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ)
        self.environment.start()
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.service = AlignmentSetupService(self.data_dir)

    def tearDown(self):
        self.service.close()
        self.temporary_directory.cleanup()
        self.environment.stop()

    def wait(self):
        if self.service._thread is not None:
            self.service._thread.join(timeout=2)
        self.assertFalse(self.service._thread is not None and self.service._thread.is_alive())

    def test_run_forces_utf8_output_for_child_process(self):
        # Windows 下子进程默认按 GBK 输出，父进程必须强制其使用 UTF-8，避免日志乱码
        self.service._run([sys.executable, "-c", "print('中文日志测试')"])
        log = self.service.log_path.read_text(encoding="utf-8")
        self.assertIn("中文日志测试", log)

    def test_initial_state_and_successful_state_transition(self):
        initial = self.service.snapshot()
        self.assertEqual(initial["status"], "idle")
        self.assertEqual(initial["phase"], "idle")
        self.assertIsNone(initial["percent"])
        self.assertIsNone(initial["updated_at"])

        with patch("app.alignment_setup.find_aligner_python") as find_python:
            find_python.return_value = r"C:\Python311\python.exe"
            with (
                patch.object(self.service, "_prepare_models") as prepare_models,
                patch.object(self.service, "_run", return_value=0) as run,
            ):
                self.service.start()
                self.wait()
        state = self.service.snapshot()
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["phase"], "ready")
        self.assertIsNone(state["percent"])
        self.assertIsNone(state["error"])
        self.assertEqual(os.environ["KARAOKE_ALIGNER_PYTHON"], r"C:\Python311\python.exe")
        find_python.cache_clear.assert_called_once()
        prepare_models.assert_called_once_with(r"C:\Python311\python.exe")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(self.service.is_ready())

    def test_start_is_idempotent_while_worker_is_active(self):
        entered = threading.Event()
        release = threading.Event()

        def worker():
            entered.set()
            release.wait(timeout=2)

        with patch.object(self.service, "_worker", side_effect=worker) as worker_mock:
            first = self.service.start()
            entered.wait(timeout=1)
            thread = self.service._thread
            second = self.service.start()
            self.assertEqual(first["phase"], "checking")
            self.assertEqual(second["phase"], "checking")
            self.assertIs(self.service._thread, thread)
            worker_mock.assert_called_once()
            release.set()
            self.wait()

    def test_retry_only_restarts_error_and_is_idempotent_when_ready(self):
        self.service._update("error", "失败", error="simulated")
        self.assertEqual(self.service.start()["status"], "error")

        def worker():
            self.service._update("ready", "完成")

        with patch.object(self.service, "_worker", side_effect=worker) as worker_mock:
            state = self.service.retry()
            self.assertEqual(state["status"], "running")
            self.wait()
            thread = self.service._thread
            self.assertEqual(self.service.snapshot()["status"], "ready")
            self.assertEqual(self.service.retry()["status"], "ready")
            self.assertIs(self.service._thread, thread)
            worker_mock.assert_called_once()

    def test_python_download_falls_back_from_huawei_to_official(self):
        calls = []

        def download(url, _target):
            calls.append(url)
            if len(calls) == 1:
                raise OSError("mirror unavailable")
            self.service._python_dir.mkdir(parents=True, exist_ok=True)
            (self.service._python_dir / "python.exe").write_bytes(b"python")

        with (
            patch.object(self.service, "_download", side_effect=download),
            patch.object(self.service, "_run", return_value=0),
            patch.object(self.service, "_probe", return_value=True),
        ):
            self.service._install_python(self.service._python_dir / "python.exe")
        self.assertEqual(calls, list(PYTHON_URLS))

    def test_python_installer_requires_valid_psf_signature(self):
        with patch.object(self.service, "_run", return_value=0) as run:
            self.service._verify_installer(Path("python-installer.exe"))
        command = run.call_args.args[0]
        self.assertIn("Get-AuthenticodeSignature", command[-1])
        self.assertIn("Python Software Foundation", command[-1])
        self.assertNotIn("$args", command[-1])
        self.assertEqual(
            run.call_args.kwargs["env"]["KARAOKE_PYTHON_INSTALLER"],
            "python-installer.exe",
        )

    def test_dependency_commands_use_domestic_indexes_then_official_fallbacks(self):
        with patch.object(self.service, "_run_with_fallback") as run_fallback:
            self.service._install_dependencies("private-python")
        torch_commands = run_fallback.call_args_list[0].args[0]
        package_commands = run_fallback.call_args_list[1].args[0]
        self.assertEqual([command[-1] for command in torch_commands], list(TORCH_URLS))
        self.assertEqual([command[-1] for command in package_commands], list(PYPI_URLS))
        self.assertIn("torchaudio", torch_commands[0])
        self.assertIn("faster-whisper", package_commands[0])

        commands = [["first", "mirror"], ["second", "official"]]
        with patch.object(self.service, "_run", side_effect=[SetupError("failed"), 0]) as run:
            self.service._run_with_fallback(commands, "安装失败")
        self.assertEqual(run.call_count, 2)

    def test_models_use_torch_cache_and_hf_mirror_fallback(self):
        with (
            patch.dict(os.environ, {"HF_TOKEN": "mirror-secret", "HUGGING_FACE_HUB_TOKEN": "hub-secret"}),
            patch.object(
                self.service,
                "_download_modelscope_model",
                side_effect=SetupError("modelscope unavailable"),
            ),
            patch.object(self.service, "_run", side_effect=[0, SetupError("failed"), 0]) as run,
        ):
            self.service._prepare_models("python")
        demucs_env = run.call_args_list[0].kwargs["env"]
        mirror_env = run.call_args_list[1].kwargs["env"]
        official_env = run.call_args_list[2].kwargs["env"]
        self.assertEqual(demucs_env["TORCH_HOME"], str(self.data_dir / "cache" / "torch"))
        self.assertEqual(mirror_env["HF_ENDPOINT"], HF_ENDPOINTS[0])
        self.assertEqual(official_env["HF_ENDPOINT"], HF_ENDPOINTS[1])
        self.assertNotIn("HF_TOKEN", mirror_env)
        self.assertNotIn("HUGGING_FACE_HUB_TOKEN", official_env)
        whisper_command = run.call_args_list[1].args[0]
        self.assertIn("snapshot_download", whisper_command[2])
        self.assertEqual(whisper_command[-2], str(self.service.model_dir))
        self.assertEqual(whisper_command[-1], WHISPER_MODELS["small"])

    def test_prepare_model_downloads_only_selected_model(self):
        with (
            patch.object(self.service, "_prepare_python", return_value="python"),
            patch.object(self.service, "_download_whisper_model") as download,
            patch.object(self.service, "_validate_environment"),
        ):
            self.service.prepare_model("medium")
            self.wait()
        download.assert_called_once_with("python")
        self.assertEqual(self.service.model_dir.name, "faster-whisper-medium")
        self.assertEqual(self.service.snapshot()["status"], "ready")

    def test_modelscope_downloads_all_files_without_hf(self):
        files = {
            "config.json": b'{"model": "small"}',
            "model.bin": b"x" * 2048,
            "tokenizer.json": b"{}",
            "vocabulary.txt": b"a\nb\n",
        }
        listing = {
            "Data": {
                "Files": [
                    {"Name": name, "Type": "blob", "Size": len(body)}
                    for name, body in files.items()
                ]
            }
        }
        responses = [FakeBodyResponse(json.dumps(listing).encode("utf-8"))]
        responses.extend(FakeBodyResponse(body) for body in files.values())
        with patch("app.alignment_setup.urllib.request.urlopen", side_effect=responses):
            self.service._download_modelscope_model("Systran/faster-whisper-small")
        for name, body in files.items():
            self.assertEqual((self.service.model_dir / name).read_bytes(), body)
        self.assertTrue(self.service._whisper_ready())

    def test_model_switched_during_preparation_is_downloaded_before_ready(self):
        entered = threading.Event()
        release = threading.Event()
        downloads = []
        selected = {"size": "small"}

        def prepare_python():
            entered.set()
            release.wait(timeout=2)
            return "python"

        def download(_interpreter):
            downloads.append(selected["size"])

        service = AlignmentSetupService(
            self.data_dir, model_size_provider=lambda: selected["size"]
        )
        try:
            with (
                patch.object(service, "_prepare_python", side_effect=prepare_python),
                patch.object(service, "_prepare_models"),
                patch.object(service, "_download_whisper_model", side_effect=download),
                patch.object(service, "_validate_environment"),
            ):
                service.start()
                self.assertTrue(entered.wait(timeout=1))
                # 准备过程中切换模型，必须登记并在报告就绪前下载新模型
                selected["size"] = "medium"
                service.prepare_model("medium")
                release.set()
                service._thread.join(timeout=2)
            self.assertEqual(downloads[-1], "medium")
            self.assertEqual(service.model_dir.name, "faster-whisper-medium")
            self.assertEqual(service.snapshot()["status"], "ready")
        finally:
            service.close()

    def test_download_progress_updates_state_message_and_percent(self):
        self.service._update("downloading_demucs", "正在准备 htdemucs 人声分离模型")
        self.service._observe_progress("[aligner] 下载人声分离模型 49%（40/80 MB）")
        state = self.service.snapshot()
        self.assertEqual(state["percent"], 49.0)
        self.assertIn("htdemucs", state["message"])
        self.assertIn("49%", state["message"])

        self.service._update("downloading_whisper", "正在准备歌词识别模型")
        self.service._observe_progress("Fetching 6 files: 100%|##########| 6/6")
        self.assertEqual(self.service.snapshot()["percent"], 100.0)

        self.service._update("installing_dependencies", "正在安装依赖")
        self.service._observe_progress("Downloading 50%")
        self.assertIsNone(self.service.snapshot()["percent"])

    def test_real_content_length_download_reports_percent(self):
        target = self.data_dir / "runtime" / "installer.exe"
        with patch(
            "app.alignment_setup.urllib.request.urlopen",
            return_value=FakeResponse([b"ab", b"cd"], length=4),
        ):
            self.service._update("installing_python", "下载")
            self.service._download("https://mirror.invalid/python.exe", target)
        self.assertEqual(target.read_bytes(), b"abcd")
        self.assertEqual(self.service.snapshot()["percent"], 100.0)
        self.assertFalse(target.with_suffix(".exe.part").exists())

    def test_unknown_content_length_keeps_percent_null(self):
        target = self.data_dir / "runtime" / "installer.exe"
        with patch(
            "app.alignment_setup.urllib.request.urlopen",
            return_value=FakeResponse([b"abc"], length=None),
        ):
            self.service._update("installing_python", "下载")
            self.service._download("https://mirror.invalid/python.exe", target)
        self.assertEqual(target.read_bytes(), b"abc")
        self.assertIsNone(self.service.snapshot()["percent"])

    def test_detail_is_sanitized_and_limited(self):
        with patch.dict(os.environ, {"LLM_API_KEY": "private-secret"}):
            self.service._detail(
                f"LLM_API_KEY=private-secret token=url-secret {Path.home()} " + "x" * 600
            )
        detail = self.service.snapshot()["detail"]
        self.assertNotIn("private-secret", detail)
        self.assertNotIn("url-secret", detail)
        self.assertNotIn(str(Path.home()), detail)
        self.assertLessEqual(len(detail), 500)

    def test_close_terminates_active_child_process(self):
        process = MagicMock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("cmd", 2), 0]
        self.service._process = process
        self.service.close()
        process.terminate.assert_called_once()
        process.kill.assert_called_once()


class AlignmentSetupApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.setup = MagicMock(spec=AlignmentSetupService)
        self.state = {
            "status": "idle",
            "phase": "idle",
            "message": "尚未开始",
            "detail": None,
            "percent": None,
            "error": None,
            "updated_at": None,
        }
        self.setup.snapshot.side_effect = lambda: dict(self.state)
        self.setup.retry.side_effect = lambda: dict(self.state)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_get_and_retry_contract_without_auto_start(self):
        app = create_app(data_dir=self.data_dir, alignment_setup_service=self.setup)
        with TestClient(app) as client:
            response = client.get("/api/alignment/setup")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), self.state)
            retry = client.post(
                "/api/alignment/setup/retry",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.json(), self.state)
            self.setup.start.assert_not_called()
        self.setup.retry.assert_called_once()
        self.setup.close.assert_called_once()

    def test_production_option_starts_setup_in_lifespan(self):
        app = create_app(
            data_dir=self.data_dir,
            alignment_setup_service=self.setup,
            auto_setup=True,
        )
        with TestClient(app):
            self.setup.start.assert_called_once()
        self.setup.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
