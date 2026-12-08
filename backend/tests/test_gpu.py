import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.gpu import _judge, parse_nvidia_smi, probe_gpu


class GpuProbeTests(unittest.TestCase):
    def test_parse_nvidia_smi_picks_largest_adapter(self):
        output = "NVIDIA GeForce GTX 1050 Ti, 4096\nNVIDIA GeForce GTX 1070, 8192\n"
        self.assertEqual(parse_nvidia_smi(output), ("NVIDIA GeForce GTX 1070", 8192))

    def test_parse_nvidia_smi_ignores_invalid_lines(self):
        self.assertIsNone(parse_nvidia_smi("N/A\n\n"))
        self.assertEqual(parse_nvidia_smi("GPU, [N/A]"), None)

    def test_judge_threshold(self):
        high = _judge("GTX 1070", 8192, "nvidia-smi")
        self.assertTrue(high.supported)
        self.assertTrue(high.resident_allowed)

        middle = _judge("GTX 1660", 6144, "nvidia-smi")
        self.assertTrue(middle.supported)
        self.assertFalse(middle.resident_allowed)
        self.assertIn("常驻", middle.reason)

        low = _judge("GTX 1650", 4096, "nvidia-smi")
        self.assertFalse(low.supported)
        self.assertFalse(low.resident_allowed)

        unknown = _judge(None, None, "unknown")
        self.assertIsNone(unknown.supported)
        self.assertIsNone(unknown.resident_allowed)
        self.assertIn("复核", unknown.reason)

    def test_probe_returns_unknown_when_tools_unavailable(self):
        with (
            patch("app.gpu._query_nvidia_smi", return_value=None),
            patch("app.gpu._registry_adapters", return_value=None),
            patch("app.gpu._wmi_adapters", return_value=None),
        ):
            probe = probe_gpu(refresh=True)
        self.assertIsNone(probe.supported)
        self.assertEqual(probe.source, "unknown")

    def test_probe_allows_six_gigabyte_card_without_resident(self):
        with patch("app.gpu._query_nvidia_smi", return_value=("GTX 1660", 6144)):
            probe = probe_gpu(refresh=True)
        self.assertTrue(probe.supported)
        self.assertFalse(probe.resident_allowed)

    def test_probe_rejects_low_vram(self):
        with patch("app.gpu._query_nvidia_smi", return_value=("GTX 1650", 4096)):
            probe = probe_gpu(refresh=True)
        self.assertFalse(probe.supported)
        self.assertFalse(probe.resident_allowed)
        self.assertIn("6 GB", probe.reason)
        self.assertIn("低于", probe.reason)


if __name__ == "__main__":
    unittest.main()
