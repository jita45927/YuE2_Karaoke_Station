import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import system_monitor


class CpuPercentTests(unittest.TestCase):
    def setUp(self):
        system_monitor._last_cpu_ticks = None

    def test_first_sample_has_no_baseline(self):
        with patch.object(system_monitor, "_read_cpu_ticks", return_value=(100, 1000)):
            self.assertIsNone(system_monitor.cpu_percent())

    def test_percent_uses_delta_between_samples(self):
        ticks = [(100, 1000), (200, 1200)]
        with patch.object(system_monitor, "_read_cpu_ticks", side_effect=ticks):
            system_monitor.cpu_percent()
            # 总 tick 增加 200、空闲增加 100 → 占用 50%
            self.assertEqual(system_monitor.cpu_percent(), 50.0)

    def test_returns_none_when_ticks_unavailable(self):
        with patch.object(system_monitor, "_read_cpu_ticks", return_value=None):
            self.assertIsNone(system_monitor.cpu_percent())


class VramUsageTests(unittest.TestCase):
    def setUp(self):
        system_monitor._vram_cache = None

    def test_percent_from_nvidia_usage(self):
        with patch("app.system_monitor.nvidia_memory_usage", return_value=(2048, 8192)):
            usage = system_monitor.vram_usage()
        self.assertEqual(usage, {"percent": 25.0, "used_mib": 2048, "total_mib": 8192})

    def test_none_when_no_nvidia_gpu(self):
        with patch("app.system_monitor.nvidia_memory_usage", return_value=None):
            self.assertIsNone(system_monitor.vram_usage())

    def test_cached_within_ttl(self):
        with patch("app.system_monitor.nvidia_memory_usage", return_value=(1024, 4096)) as query:
            system_monitor.vram_usage()
            system_monitor.vram_usage()
        self.assertEqual(query.call_count, 1)


class SystemStatsTests(unittest.TestCase):
    def test_payload_shape(self):
        with (
            patch.object(system_monitor, "cpu_percent", return_value=12.3),
            patch.object(
                system_monitor,
                "memory_usage",
                return_value={"percent": 40.0, "used_mib": 8192, "total_mib": 20480},
            ),
            patch.object(system_monitor, "vram_usage", return_value=None),
        ):
            payload = system_monitor.system_stats()
        self.assertEqual(payload["cpu"], {"percent": 12.3})
        self.assertEqual(payload["memory"]["percent"], 40.0)
        self.assertIsNone(payload["vram"])

    def test_payload_retries_cpu_after_first_sample(self):
        with (
            patch.object(system_monitor, "cpu_percent", side_effect=[None, 33.0]),
            patch.object(system_monitor, "memory_usage", return_value=None),
            patch.object(system_monitor, "vram_usage", return_value=None),
            patch.object(system_monitor.time, "sleep"),
        ):
            payload = system_monitor.system_stats()
        self.assertEqual(payload["cpu"], {"percent": 33.0})


if __name__ == "__main__":
    unittest.main()
