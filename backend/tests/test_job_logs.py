import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.job_logs import JobLogStore


class JobLogStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.store = JobLogStore(Path(self.temporary_directory.name) / "logs")

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_tail_returns_new_lines_and_next_offset(self) -> None:
        self.store.append("job-1", "第一行")
        self.store.append("job-1", "第二行")
        first = self.store.tail("job-1", after=0)
        self.assertEqual(len(first["lines"]), 2)
        self.assertEqual(first["next"], 2)
        self.assertIn("第一行", first["lines"][0])

        self.store.append("job-1", "第三行")
        second = self.store.tail("job-1", after=first["next"])
        self.assertEqual(len(second["lines"]), 1)
        self.assertIn("第三行", second["lines"][0])
        self.assertEqual(second["next"], 3)

    def test_consecutive_duplicate_lines_are_skipped(self) -> None:
        self.store.append("job-1", "重复")
        self.store.append("job-1", "重复")
        self.store.append("job-1", "变化")
        lines = self.store.tail("job-1")["lines"]
        self.assertEqual(len(lines), 2)
        self.assertIn("重复", lines[0])
        self.assertIn("变化", lines[1])

    def test_tail_limit_keeps_latest_lines(self) -> None:
        for index in range(20):
            self.store.append("job-1", f"line-{index}")
        result = self.store.tail("job-1", after=0, limit=5)
        self.assertEqual(len(result["lines"]), 5)
        self.assertIn("line-19", result["lines"][-1])
        self.assertEqual(result["next"], 20)

    def test_unknown_job_returns_empty(self) -> None:
        result = self.store.tail("missing")
        self.assertEqual(result["lines"], [])
        self.assertEqual(result["total"], 0)

    def test_remove_deletes_log(self) -> None:
        self.store.append("job-1", "内容")
        self.store.remove("job-1")
        self.assertEqual(self.store.tail("job-1")["lines"], [])

    def test_job_ids_are_sanitized(self) -> None:
        self.store.append("../../evil", "内容")
        files = list(Path(self.temporary_directory.name, "logs").glob("*.log"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].name, "evil.log")


if __name__ == "__main__":
    unittest.main()
