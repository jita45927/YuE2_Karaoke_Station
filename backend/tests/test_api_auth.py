import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.job_service import GenerationJobService
from app.main import create_app
from app.settings_store import SettingsStore
from test_jobs import FakeClient


class ApiAuthTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.clients: list[TestClient] = []
        self.job_services: list[GenerationJobService] = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        for jobs in self.job_services:
            jobs.close()
        self.temporary_directory.cleanup()

    def build_client(self) -> TestClient:
        settings = SettingsStore(self.data_dir / "settings.json")
        jobs = GenerationJobService(
            self.data_dir, settings, FakeClient(), poll_interval=0
        )
        app = create_app(settings, data_dir=self.data_dir, job_service=jobs)
        self.job_services.append(jobs)
        client = TestClient(app)
        self.clients.append(client)
        return client

    def test_token_required_for_api_requests(self):
        token = "test-api-token"
        with patch.dict(os.environ, {"KARAOKE_API_TOKEN": token}):
            client = self.build_client()
            missing = client.get("/api/songs")
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(missing.json()["detail"], "缺少本机访问令牌")

            by_header = client.get("/api/songs", headers={"X-Karaoke-Token": token})
            self.assertEqual(by_header.status_code, 200)

            by_query = client.get(f"/api/songs?token={token}")
            self.assertEqual(by_query.status_code, 200)

            wrong = client.get("/api/songs", headers={"X-Karaoke-Token": "wrong"})
            self.assertEqual(wrong.status_code, 401)

    def test_health_is_exempt_from_token(self):
        with patch.dict(os.environ, {"KARAOKE_API_TOKEN": "test-api-token"}):
            client = self.build_client()
            response = client.get("/api/health")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["service"], "karaoke-backend")

    def test_auth_disabled_without_token_env(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KARAOKE_API_TOKEN", None)
            client = self.build_client()
            response = client.get("/api/songs")
            self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
