import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.gpu import (
    _dedicated_adapters,
    _is_integrated,
    _judge,
    nvidia_memory_usage,
    parse_nvidia_smi,
    probe_gpu,
)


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


class IntegratedGpuTests(unittest.TestCase):
    def test_integrated_names(self):
        for name in (
            "Intel(R) Iris(R) Xe Graphics",
            "Intel(R) UHD Graphics 620",
            "Intel(R) HD Graphics 530",
            "Intel(R) Arc(TM) Graphics",
            "Intel(R) Arc(TM) 140V Graphics",
            "AMD Radeon(TM) Graphics",
            "AMD Radeon(TM) Vega 8 Graphics",
            "AMD Radeon 780M",
            "Qualcomm Adreno 680",
        ):
            with self.subTest(name=name):
                self.assertTrue(_is_integrated(name))

    def test_discrete_names_are_not_integrated(self):
        for name in (
            "Intel(R) Arc(TM) A770 Graphics",
            "Intel(R) Arc(TM) B580 Graphics",
            "NVIDIA GeForce RTX 4060",
            "AMD Radeon RX 6600 XT",
            "AMD Radeon Pro W6800",
            "AMD Radeon VII",
        ):
            with self.subTest(name=name):
                self.assertFalse(_is_integrated(name))

    def test_registry_without_discrete_gpu_is_rejected(self):
        with (
            patch("app.gpu._query_nvidia_smi", return_value=None),
            patch(
                "app.gpu._registry_adapters",
                return_value=[("Intel(R) Iris(R) Xe Graphics", 0)],
            ),
            patch("app.gpu._wmi_adapters", return_value=None),
        ):
            probe = probe_gpu(refresh=True)
        self.assertFalse(probe.supported)
        self.assertEqual(probe.source, "registry")
        self.assertIn("未检测到独立显卡", probe.reason)

    def test_amd_apu_only_is_rejected(self):
        with (
            patch("app.gpu._query_nvidia_smi", return_value=None),
            patch(
                "app.gpu._registry_adapters",
                return_value=[("AMD Radeon(TM) Graphics", 0)],
            ),
            patch("app.gpu._wmi_adapters", return_value=None),
        ):
            probe = probe_gpu(refresh=True)
        self.assertFalse(probe.supported)

    def test_adapter_with_readable_memory_is_kept(self):
        adapters = [("Intel(R) Iris(R) Xe Graphics", 0), ("GTX 1660", 6 * 1024**3)]
        self.assertEqual(_dedicated_adapters(adapters), [("GTX 1660", 6 * 1024**3)])


class NvidiaMemoryUsageTests(unittest.TestCase):
    def test_returns_largest_adapter_usage(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="1000, 4096\n2000, 8192\n"
        )
        with (
            patch("app.gpu._nvidia_smi_candidates", return_value=[__file__]),
            patch("app.gpu.subprocess.run", return_value=completed),
        ):
            self.assertEqual(nvidia_memory_usage(), (2000, 8192))

    def test_returns_none_when_query_fails(self):
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="")
        with (
            patch("app.gpu._nvidia_smi_candidates", return_value=[__file__]),
            patch("app.gpu.subprocess.run", return_value=failed),
        ):
            self.assertIsNone(nvidia_memory_usage())

    def test_returns_none_without_executable(self):
        with patch("app.gpu._nvidia_smi_candidates", return_value=[]):
            self.assertIsNone(nvidia_memory_usage())


if __name__ == "__main__":
    unittest.main()
