"""批次 B3：API Key 使用 Windows DPAPI 加密落盘，并在权限收紧失败时告警。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.secret_store import PREFIX, protect_secret, unprotect_secret
from app.settings_store import SettingsStore, SettingsUpdate


class DpapiRoundTripTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("win"), "DPAPI 仅在 Windows 可用")
    def test_protect_and_unprotect_round_trip(self) -> None:
        ciphertext = protect_secret("sk-test")
        self.assertTrue(ciphertext.startswith(PREFIX))
        self.assertNotIn("sk-test", ciphertext)
        self.assertEqual(unprotect_secret(ciphertext), "sk-test")

    def test_empty_and_legacy_plaintext_pass_through(self) -> None:
        self.assertEqual(protect_secret(""), "")
        self.assertEqual(unprotect_secret(""), "")
        self.assertEqual(unprotect_secret("plain-key"), "plain-key")

    @unittest.skipUnless(sys.platform.startswith("win"), "DPAPI 仅在 Windows 可用")
    def test_corrupt_ciphertext_falls_back_to_empty(self) -> None:
        self.assertEqual(unprotect_secret(PREFIX + "not-base64!!"), "")


class SettingsSecretStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.settings_path = Path(self.temporary_directory.name) / "settings.json"
        self.store = SettingsStore(self.settings_path)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_keys_are_encrypted_on_disk_and_readable_after_reload(self) -> None:
        self.store.update(
            SettingsUpdate(runninghub_api_key="sk-test", llm_api_key="sk-llm")
        )
        stored_text = self.settings_path.read_text(encoding="utf-8")
        if sys.platform.startswith("win"):
            self.assertNotIn("sk-test", stored_text)
            self.assertNotIn("sk-llm", stored_text)
            stored = json.loads(stored_text)
            self.assertTrue(stored["runninghub"]["api_key"].startswith(PREFIX))
            self.assertTrue(stored["llm"]["api_key"].startswith(PREFIX))

        reloaded = SettingsStore(self.settings_path).secrets()
        self.assertEqual(reloaded.runninghub.api_key, "sk-test")
        self.assertEqual(reloaded.llm.api_key, "sk-llm")

    def test_legacy_plaintext_settings_are_readable(self) -> None:
        self.settings_path.write_text(
            json.dumps(
                {
                    "generation_engine": "api",
                    "runninghub": {
                        "api_key": "legacy-rh",
                        "workflow_id": "1234567890",
                    },
                    "llm": {
                        "base_url": "https://api.example.com/v1",
                        "model": "legacy-model",
                        "api_key": "legacy-llm",
                    },
                }
            ),
            encoding="utf-8",
        )
        secrets = SettingsStore(self.settings_path).secrets()
        self.assertEqual(secrets.runninghub.api_key, "legacy-rh")
        self.assertEqual(secrets.llm.api_key, "legacy-llm")
        self.assertEqual(secrets.llm.model, "legacy-model")

    def test_permission_failure_surfaces_security_warning(self) -> None:
        with patch("app.settings_store._restrict_permissions", return_value=False):
            self.store.update(SettingsUpdate(runninghub_api_key="sk-test"))

        warning = self.store.get_public().security_warning
        self.assertIsNotNone(warning)
        self.assertIn("权限", warning)

    def test_permission_success_clears_security_warning(self) -> None:
        with patch("app.settings_store._restrict_permissions", return_value=False):
            self.store.update(SettingsUpdate(runninghub_api_key="sk-test"))
        with patch("app.settings_store._restrict_permissions", return_value=True):
            self.store.update(SettingsUpdate(runninghub_api_key="sk-test"))
        self.assertIsNone(self.store.get_public().security_warning)


if __name__ == "__main__":
    unittest.main()
