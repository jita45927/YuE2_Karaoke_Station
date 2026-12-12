import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

import app.settings_store as settings_store_module
from app.main import create_app
from app.gpu import GpuProbe
from app.settings_store import (
    DEFAULT_RUNNINGHUB_WORKFLOW_ID,
    SettingsStore,
    SettingsUpdate,
)


class FakeLocalEngine:
    installed = True

    def __init__(self, model_dir: Path) -> None:
        self.model_dir = model_dir

    def models_ready(self) -> bool:
        return False

    def snapshot(self, downloader=None) -> dict:
        return {
            "installed": True,
            "running": False,
            "models_ready": False,
            "url": "http://127.0.0.1:8087",
            "engine_dir": "fake",
            "model_dir": str(self.model_dir),
            "download": downloader.snapshot() if downloader is not None else None,
        }


class SettingsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.settings_path = Path(self.temporary_directory.name) / "settings.json"
        self.store = SettingsStore(self.settings_path)
        self.local_engine = FakeLocalEngine(Path(self.temporary_directory.name) / "models")
        self.client = TestClient(create_app(self.store, local_engine=self.local_engine))

    def tearDown(self) -> None:
        self.client.close()
        self.temporary_directory.cleanup()

    def test_health_and_default_settings(self) -> None:
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(
            health.json(),
            {
                "status": "ok",
                "service": "karaoke-backend",
                "version": "1.0.0-dev.3",
                "nonce": "",
            },
        )

        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "generation_engine": "api",
                "runninghub_workflow_id": DEFAULT_RUNNINGHUB_WORKFLOW_ID,
                "has_runninghub_key": False,
                "llm_base_url": "",
                "llm_model": "",
                "has_llm_key": False,
                "alignment_model_size": "small",
                "vram_policy": "idle",
                "vram_idle_minutes": 10,
                "local_model_variant": "q8_0",
                "security_warning": None,
            },
        )

    def test_vram_policy_is_saved_and_validated(self) -> None:
        response = self.client.put(
            "/api/settings", json={"vram_policy": "release", "vram_idle_minutes": 25}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["vram_policy"], "release")
        self.assertEqual(response.json()["vram_idle_minutes"], 25)
        self.assertEqual(self.store.vram_policy(), "release")
        self.assertEqual(self.store.vram_idle_minutes(), 25)

        self.assertEqual(
            self.client.put("/api/settings", json={"vram_idle_minutes": 4}).status_code, 422
        )
        self.assertEqual(
            self.client.put("/api/settings", json={"vram_idle_minutes": 31}).status_code, 422
        )
        self.assertEqual(
            self.client.put("/api/settings", json={"vram_policy": "always"}).status_code, 422
        )

    def test_local_model_variant_is_saved_and_validated(self) -> None:
        response = self.client.put("/api/settings", json={"local_model_variant": "q6_k"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["local_model_variant"], "q6_k")
        self.assertEqual(self.store.local_model_variant(), "q6_k")

        rejected = self.client.put("/api/settings", json={"local_model_variant": "q4_0"})
        self.assertEqual(rejected.status_code, 422)

    def test_unknown_stored_variant_falls_back_to_default(self) -> None:
        self.settings_path.write_text(
            json.dumps({"local": {"model_variant": "q4_0"}}), encoding="utf-8"
        )
        self.assertEqual(self.store.local_model_variant(), "q8_0")

    def test_alignment_model_is_saved_and_download_requested(self) -> None:
        with patch("app.main.AlignmentSetupService.prepare_model") as prepare:
            response = self.client.put("/api/settings", json={"alignment_model_size": "medium"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["alignment_model_size"], "medium")
        self.assertEqual(self.store.alignment_model(), "medium")
        prepare.assert_called_once_with("medium")

        rejected = self.client.put("/api/settings", json={"alignment_model_size": "huge"})
        self.assertEqual(rejected.status_code, 422)

    def test_switching_to_local_engine_starts_model_download(self) -> None:
        supported = GpuProbe(
            True, "RTX 4080", 16384, "nvidia-smi", "显存约 16.0 GB", True
        )
        with (
            patch("app.main.probe_gpu", return_value=supported),
            patch("app.main.ModelDownloader.ensure") as ensure,
        ):
            response = self.client.put("/api/settings", json={"generation_engine": "local"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["generation_engine"], "local")
        self.assertEqual(self.store.generation_engine(), "local")
        ensure.assert_called_once()

        with patch("app.main.ModelDownloader.cancel") as cancel:
            response = self.client.put("/api/settings", json={"generation_engine": "api"})
        self.assertEqual(response.status_code, 200)
        cancel.assert_called_once()

        rejected = self.client.put("/api/settings", json={"generation_engine": "gpu"})
        self.assertEqual(rejected.status_code, 422)

    def test_switching_to_local_engine_rejected_when_vram_is_low(self) -> None:
        blocked = GpuProbe(
            False, "GTX 750", 2048, "nvidia-smi", "显存约 2.0 GB，低于所需的 6 GB", False
        )
        with patch("app.main.probe_gpu", return_value=blocked):
            response = self.client.put("/api/settings", json={"generation_engine": "local"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("6 GB", response.json()["detail"])
        self.assertEqual(self.store.generation_engine(), "api")

    def test_resident_policy_rejected_below_eight_gigabytes(self) -> None:
        middle = GpuProbe(
            True,
            "GTX 1660",
            6144,
            "nvidia-smi",
            "显存约 6.0 GB，可本地生成，但不支持常驻显存",
            False,
        )
        with patch("app.main.probe_gpu", return_value=middle):
            response = self.client.put("/api/settings", json={"vram_policy": "resident"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("8 GB", response.json()["detail"])
        self.assertEqual(self.store.vram_policy(), "idle")

    def test_settings_save_without_echoing_secrets(self) -> None:
        response = self.client.put(
            "/api/settings",
            json={
                "runninghub_workflow_id": "1234567890",
                "runninghub_api_key": "runninghub-secret",
                "llm_base_url": "https://llm.example.com/v1",
                "llm_model": "music-assistant",
                "llm_api_key": "llm-secret",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["has_runninghub_key"])
        self.assertTrue(response.json()["has_llm_key"])
        self.assertNotIn("runninghub-secret", response.text)
        self.assertNotIn("llm-secret", response.text)

        read_back = self.client.get("/api/settings")
        self.assertEqual(read_back.json(), response.json())
        self.assertNotIn("api_key", read_back.text)
        self.assertNotIn("runninghub-secret", read_back.text)
        self.assertNotIn("llm-secret", read_back.text)

        stored_text = self.settings_path.read_text(encoding="utf-8")
        self.assertNotIn("runninghub-secret", stored_text)
        self.assertNotIn("llm-secret", stored_text)
        stored = json.loads(stored_text)
        if sys.platform.startswith("win"):
            self.assertTrue(stored["runninghub"]["api_key"].startswith("dpapi:"))
            self.assertTrue(stored["llm"]["api_key"].startswith("dpapi:"))
        else:
            self.assertEqual(stored["runninghub"]["api_key"], "runninghub-secret")
            self.assertEqual(stored["llm"]["api_key"], "llm-secret")

    def test_empty_key_fields_persist_existing_keys(self) -> None:
        self.client.put(
            "/api/settings",
            json={
                "runninghub_api_key": "runninghub-secret",
                "llm_api_key": "llm-secret",
            },
        )
        response = self.client.put(
            "/api/settings",
            json={
                "runninghub_api_key": "",
                "llm_api_key": "   ",
                "llm_model": "updated-model",
            },
        )
        self.assertEqual(response.status_code, 200)
        stored = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["llm"]["model"], "updated-model")
        secrets = SettingsStore(self.settings_path).secrets()
        self.assertEqual(secrets.runninghub.api_key, "runninghub-secret")
        self.assertEqual(secrets.llm.api_key, "llm-secret")

    def test_llm_base_url_must_be_https(self) -> None:
        rejected = self.client.put(
            "/api/settings", json={"llm_base_url": "http://example.com/v1"}
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertIn("https", rejected.json()["detail"])

        rejected_credentials = self.client.put(
            "/api/settings", json={"llm_base_url": "https://user:pass@example.com/v1"}
        )
        self.assertEqual(rejected_credentials.status_code, 422)

        rejected_scheme = self.client.put(
            "/api/settings", json={"llm_base_url": "ftp://example.com/v1"}
        )
        self.assertEqual(rejected_scheme.status_code, 422)

        too_long = self.client.put(
            "/api/settings", json={"llm_base_url": "https://example.com/" + "a" * 300}
        )
        self.assertEqual(too_long.status_code, 422)

        for allowed in (
            "https://api.example.com/v1",
            "http://127.0.0.1:11434/v1",
            "http://localhost:1234/v1",
            "http://[::1]:11434/v1",
            "",
        ):
            response = self.client.put("/api/settings", json={"llm_base_url": allowed})
            self.assertEqual(response.status_code, 200, (allowed, response.text))

    def test_corrupt_settings_is_quarantined_and_self_heals(self) -> None:
        self.settings_path.write_text("{broken", encoding="utf-8")

        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["runninghub_workflow_id"], DEFAULT_RUNNINGHUB_WORKFLOW_ID)

        backups = list(self.settings_path.parent.glob("settings.json.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "{broken")

        healed = self.client.put("/api/settings", json={"runninghub_workflow_id": "123456"})
        self.assertEqual(healed.status_code, 200)
        self.assertEqual(healed.json()["runninghub_workflow_id"], "123456")
        stored = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["runninghub"]["workflow_id"], "123456")

    def test_failed_atomic_replace_preserves_previous_file(self) -> None:
        self.store.update(SettingsUpdate(runninghub_api_key="original-secret"))
        original_bytes = self.settings_path.read_bytes()

        with patch("app.settings_store.os.replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                self.store.update(SettingsUpdate(runninghub_api_key="new-secret"))

        self.assertEqual(self.settings_path.read_bytes(), original_bytes)
        self.assertEqual(list(self.settings_path.parent.glob("*.tmp")), [])
        secrets = SettingsStore(self.settings_path).secrets()
        self.assertEqual(secrets.runninghub.api_key, "original-secret")


class SecretPermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.settings_path = Path(self.temporary_directory.name) / "settings.json"
        self.store = SettingsStore(self.settings_path)
        settings_store_module._HARDENED_PATHS.clear()

    def tearDown(self) -> None:
        settings_store_module._HARDENED_PATHS.clear()
        self.temporary_directory.cleanup()

    def test_windows_branch_runs_icacls_for_current_user(self) -> None:
        completed = MagicMock(returncode=0)
        completed.stdout = b""
        with (
            patch("app.settings_store._is_windows", return_value=True),
            patch("app.settings_store.subprocess.run", return_value=completed) as runner,
            patch.dict("os.environ", {"USERDOMAIN": "TESTDOM", "USERNAME": "tester"}),
        ):
            result = self.store.update(SettingsUpdate(runninghub_api_key="win-secret"))

        self.assertTrue(result.has_runninghub_key)
        args = runner.call_args.args[0]
        self.assertEqual(args[0], "icacls")
        self.assertTrue(args[1].endswith(".tmp"))
        self.assertEqual(args[2:], ["/inheritance:r", "/grant:r", "TESTDOM\\tester:(F)"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 10)
        self.assertFalse(runner.call_args.kwargs["check"])

    def test_icacls_failure_does_not_block_settings_update(self) -> None:
        with (
            patch("app.settings_store._is_windows", return_value=True),
            patch("app.settings_store.subprocess.run", side_effect=OSError("missing icacls")),
            patch.dict("os.environ", {"USERDOMAIN": "TESTDOM", "USERNAME": "tester"}),
            self.assertLogs("app.settings_store", level="WARNING"),
        ):
            result = self.store.update(SettingsUpdate(runninghub_api_key="still-saved"))

        self.assertTrue(result.has_runninghub_key)
        secrets = SettingsStore(self.settings_path).secrets()
        self.assertEqual(secrets.runninghub.api_key, "still-saved")


if __name__ == "__main__":
    unittest.main()
