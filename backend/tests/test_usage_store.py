import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models import GenerationJob, GenerationRequest
from app.usage_store import UsageStore, usage_note


def make_job(job_id: str = "job-1", song_id: str = "song-1") -> GenerationJob:
    return GenerationJob(
        id=job_id,
        song_id=song_id,
        provider="runninghub",
        provider_task_id="rh-task",
        status="succeeded",
        request=GenerationRequest(
            title="测试歌曲",
            duration_seconds=60,
            steps=8,
            cfg=2.0,
            seed=1,
        ),
        created_at="2026-12-09T00:00:00Z",
        updated_at="2026-12-09T00:00:00Z",
    )


def write_events(store: UsageStore, events: list[dict]) -> None:
    store.directory.mkdir(parents=True, exist_ok=True)
    with store.path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def event(identifier: str, kind: str, at: str, **fields) -> dict:
    return {"version": 1, "id": identifier, "kind": kind, "at": at, **fields}


class UsageStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary_directory.name) / "usage"
        self.store = UsageStore(self.directory)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_cloud_usage_strings_are_parsed_and_summed(self) -> None:
        job = make_job()
        self.assertTrue(
            self.store.record_cloud_job(
                job,
                {
                    "consumeCoins": "1.5",
                    "consumeMoney": "0.25",
                    "thirdPartyConsumeMoney": "0.05",
                    "taskCostTime": "35",
                },
                provider_status="SUCCESS",
            )
        )
        stats = self.store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertEqual(stats["cloud"]["tasks_with_usage"], 1)
        self.assertAlmostEqual(stats["cloud"]["consume_coins"], 1.5)
        self.assertAlmostEqual(stats["cloud"]["consume_money"], 0.25)
        self.assertAlmostEqual(stats["cloud"]["third_party_money"], 0.05)
        self.assertAlmostEqual(stats["cloud"]["task_cost_seconds"], 35.0)

    def test_cloud_event_deduplicated_by_job_id(self) -> None:
        job = make_job()
        self.assertTrue(self.store.record_cloud_job(job, {"consumeCoins": "1"}))
        self.assertFalse(self.store.record_cloud_job(job, {"consumeCoins": "1"}))
        stats = self.store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertAlmostEqual(stats["cloud"]["consume_coins"], 1.0)

    def test_missing_usage_records_task_with_zero_cost(self) -> None:
        self.assertTrue(self.store.record_cloud_job(make_job(), None, provider_status="FAILED"))
        stats = self.store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertEqual(stats["cloud"]["tasks_with_usage"], 0)
        self.assertEqual(stats["cloud"]["consume_money"], 0.0)
        self.assertEqual(stats["cloud"]["task_cost_seconds"], 0.0)

    def test_llm_tokens_and_missing_usage(self) -> None:
        self.assertTrue(
            self.store.record_llm_call(
                request_id="req-1",
                round_index=0,
                model="deepseek-flash",
                usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                context={"system_tokens": 80, "tool_tokens": 20, "total_tokens": 120},
            )
        )
        self.assertTrue(
            self.store.record_llm_call(
                request_id="req-1", round_index=1, model="deepseek-flash", usage=None
            )
        )
        stats = self.store.stats("all")
        self.assertEqual(stats["llm"]["calls"], 2)
        self.assertEqual(stats["llm"]["calls_with_usage"], 1)
        self.assertEqual(stats["llm"]["prompt_tokens"], 100)
        self.assertEqual(stats["llm"]["completion_tokens"], 20)
        self.assertEqual(stats["llm"]["total_tokens"], 120)
        events = [
            json.loads(line)
            for line in self.store.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(events[0]["context"]["system_tokens"], 80)
        self.assertEqual(events[0]["context"]["tool_tokens"], 20)
        self.assertNotIn("context", events[1])

    def test_week_starts_monday_local(self) -> None:
        # 北京时间 2026-12-09 12:00（周三），本周一 00:00 对应 UTC 2026-12-06T16:00Z
        now = datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc)
        write_events(
            self.store,
            [
                event("cloud:old", "cloud_music", "2026-12-06T15:59:59Z", consume_money=1),
                event("cloud:new", "cloud_music", "2026-12-06T16:00:01Z", consume_money=2),
            ],
        )
        stats = self.store.stats("week", now=now)
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertAlmostEqual(stats["cloud"]["consume_money"], 2.0)

    def test_rolling_periods(self) -> None:
        now = datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc)

        def at(days: float) -> str:
            moment = now - timedelta(days=days)
            return moment.isoformat(timespec="seconds").replace("+00:00", "Z")

        write_events(
            self.store,
            [
                event("cloud:d2", "cloud_music", at(2), consume_money=1),
                event("cloud:d10", "cloud_music", at(10), consume_money=1),
                event("cloud:d40", "cloud_music", at(40), consume_money=1),
                event("cloud:d100", "cloud_music", at(100), consume_money=1),
            ],
        )
        self.assertEqual(self.store.stats("3d", now=now)["cloud"]["tasks"], 1)
        self.assertEqual(self.store.stats("month", now=now)["cloud"]["tasks"], 2)
        self.assertEqual(self.store.stats("3month", now=now)["cloud"]["tasks"], 3)
        self.assertEqual(self.store.stats("all", now=now)["cloud"]["tasks"], 4)

    def test_corrupt_jsonl_is_skipped(self) -> None:
        self.store.directory.mkdir(parents=True, exist_ok=True)
        valid = event("cloud:ok", "cloud_music", "2026-12-09T00:00:00Z", consume_money=0.5)
        with self.store.path.open("w", encoding="utf-8") as handle:
            handle.write("\n")
            handle.write("{not json}\n")
            handle.write("[1, 2, 3]\n")
            handle.write(json.dumps(valid) + "\n")
        stats = self.store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)
        self.assertAlmostEqual(stats["cloud"]["consume_money"], 0.5)

    def test_duplicate_ids_in_file_counted_once(self) -> None:
        duplicated = event("cloud:dup", "cloud_music", "2026-12-09T00:00:00Z", consume_money=1)
        write_events(self.store, [duplicated, dict(duplicated)])
        stats = self.store.stats("all")
        self.assertEqual(stats["cloud"]["tasks"], 1)

    def test_usage_note_formats_coins_and_money(self) -> None:
        self.assertEqual(
            usage_note({"consumeCoins": "1.5", "consumeMoney": "0.25"}),
            "本次消耗 RH币 1.5 / 金额 ¥0.25",
        )
        self.assertEqual(usage_note({"consumeCoins": "2"}), "本次消耗 RH币 2")
        self.assertEqual(usage_note({"consumeMoney": "0.5"}), "本次消耗 金额 ¥0.5")
        self.assertEqual(usage_note({}), "")
        self.assertEqual(usage_note(None), "")

    def test_write_failure_is_best_effort(self) -> None:
        blocked = Path(self.temporary_directory.name) / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        store = UsageStore(blocked)
        self.assertFalse(store.record_cloud_job(make_job(), {"consumeCoins": "1"}))
        self.assertEqual(store.stats("all")["cloud"]["tasks"], 0)


if __name__ == "__main__":
    unittest.main()
