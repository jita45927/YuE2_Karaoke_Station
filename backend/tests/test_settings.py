import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.main import create_app
from app.settings_store import (
    DEFAULT_RUNNINGHUB_WORKFLOW_ID,
    SettingsStore,
    SettingsUpdate,
)


class SettingsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.settings_path = Path(self.temporary_directory.name) / "settings.json"
        self.store = SettingsStore(self.settings_path)
        self.client = TestClient(create_app(self.store))

    def tearDown(self) -> None:
        self.client.close()
        self.temporary_directory.cleanup()

    def test_health_and_default_settings(self) -> None:
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(
            health.json(),
            {"status": "ok", "service": "karaoke-backend"},
        )

        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "runninghub_workflow_id": DEFAULT_RUNNINGHUB_WORKFLOW_ID,
                "has_runninghub_key": False,
                "llm_base_url": "",
                "llm_model": "",
                "has_llm_key": False,
            },
        )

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

        stored = json.loads(self.settings_path.read_text(encoding="utf-8"))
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
        self.assertEqual(stored["runninghub"]["api_key"], "runninghub-secret")
        self.assertEqual(stored["llm"]["api_key"], "llm-secret")
        self.assertEqual(stored["llm"]["model"], "updated-model")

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
        stored = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["runninghub"]["api_key"], "original-secret")


if __name__ == "__main__":
    unittest.main()
