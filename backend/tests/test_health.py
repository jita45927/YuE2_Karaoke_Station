import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.main import create_app
from app.settings_store import SettingsStore


class HealthNonceTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def build_client(self) -> TestClient:
        app = create_app(
            SettingsStore(self.data_dir / "settings.json"),
            data_dir=self.data_dir,
        )
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def test_health_returns_configured_nonce(self):
        with patch.dict(os.environ, {"KARAOKE_HEALTH_NONCE": "a1b2c3d4"}):
            body = self.build_client().get("/api/health").json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["service"], "karaoke-backend")
        self.assertEqual(body["nonce"], "a1b2c3d4")

    def test_health_returns_empty_nonce_without_env(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KARAOKE_HEALTH_NONCE", None)
            body = self.build_client().get("/api/health").json()
        self.assertEqual(body["nonce"], "")


if __name__ == "__main__":
    unittest.main()
