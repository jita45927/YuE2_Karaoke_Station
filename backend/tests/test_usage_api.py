import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.main import create_app
from app.settings_store import SettingsStore
from app.usage_store import UsageStore

from test_usage_store import make_job


class UsageApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name) / "data"
        self.store = SettingsStore(self.data_dir / "settings.json")
        self.usage = UsageStore(self.data_dir / "usage")
        self.client = TestClient(
            create_app(self.store, data_dir=self.data_dir, usage_store=self.usage)
        )

    def tearDown(self) -> None:
        self.client.close()
        self.temporary_directory.cleanup()

    def test_empty_stats_returns_zeros(self) -> None:
        response = self.client.get("/api/usage/stats?period=week")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["period"], "week")
        self.assertEqual(body["timezone"], "Asia/Shanghai")
        self.assertEqual(body["cloud"]["tasks"], 0)
        self.assertEqual(body["cloud"]["consume_money"], 0.0)
        self.assertEqual(body["llm"]["calls"], 0)
        self.assertEqual(body["llm"]["total_tokens"], 0)

    def test_stats_returns_cloud_and_llm_sums(self) -> None:
        self.usage.record_cloud_job(
            make_job(job_id="job-1", song_id="song-1"),
            {
                "consumeCoins": "1.5",
                "consumeMoney": "0.25",
                "thirdPartyConsumeMoney": "0.05",
                "taskCostTime": "35",
            },
            provider_status="SUCCESS",
        )
        self.usage.record_llm_call(
            request_id="req-1",
            round_index=0,
            model="deepseek-flash",
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        )
        response = self.client.get("/api/usage/stats?period=all")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["cloud"]["tasks"], 1)
        self.assertAlmostEqual(body["cloud"]["consume_coins"], 1.5)
        self.assertAlmostEqual(body["cloud"]["consume_money"], 0.25)
        self.assertEqual(body["llm"]["calls"], 1)
        self.assertEqual(body["llm"]["prompt_tokens"], 100)
        self.assertEqual(body["llm"]["total_tokens"], 120)

    def test_invalid_period_returns_422(self) -> None:
        response = self.client.get("/api/usage/stats?period=year")
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
