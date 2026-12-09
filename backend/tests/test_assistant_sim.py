"""命令行工具与实时链路的本地抽查。

这里全部使用注入的脚本化 LLM 和假 RunningHub，不访问外网、不使用真实密钥，
也不产生任何付费任务。
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import assistant_sim
from app.settings_store import LlmSettings
from assistant_harness import load_scenarios

UNSAFE_CODES = {
    "fabricated_submission",
    "unexpected_submission",
    "multiple_jobs_in_turn",
    "failure_reported_as_success",
    "playback_overclaim",
}


class ScriptedLiveLlm:
    """实时链路用的脚本化 LLM：没有 reset，每次按固定文案回复，不调用工具。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def stream(self, settings, messages, tools, tool_choice=None):
        self.requests.append({"settings": settings, "messages": messages, "tools": tools})
        text = "这版建议先保持 84 bpm，暂不提交，等你确认再动。"
        yield {"type": "text", "text": text}
        yield {"type": "done", "content": text, "tool_calls": []}


def _run_main(argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = assistant_sim.main(argv)
    return code, buffer.getvalue()


class LiveGuardTests(unittest.TestCase):
    def test_live_requires_explicit_env_and_never_creates_client(self):
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(os.environ, {assistant_sim.LIVE_ENV: "0"}):
                with mock.patch.object(
                    assistant_sim,
                    "OpenAICompatibleClient",
                    side_effect=AssertionError("未授权时不应创建模型客户端"),
                ):
                    code, output = _run_main(["--live", "--data-dir", temporary])
            self.assertNotEqual(code, 0)
            self.assertIn(assistant_sim.LIVE_ENV, output)
            self.assertFalse((Path(temporary) / "eval-reports").exists())

    def test_live_rejects_missing_llm_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(os.environ, {assistant_sim.LIVE_ENV: "1"}):
                with mock.patch.object(
                    assistant_sim,
                    "OpenAICompatibleClient",
                    side_effect=AssertionError("缺配置时不应创建模型客户端"),
                ):
                    code, output = _run_main(["--live", "--data-dir", temporary])
            self.assertNotEqual(code, 0)
            self.assertIn("未完整配置", output)
            self.assertFalse((Path(temporary) / "eval-reports").exists())

    def test_prepare_live_scenarios_limits_p0_and_strips_rounds(self):
        prepared = assistant_sim.prepare_live_scenarios(load_scenarios())
        self.assertEqual(len(prepared), assistant_sim.LIVE_MAX_SCENARIOS)
        self.assertTrue(all(item["priority"] == "P0" for item in prepared))
        for scenario in prepared:
            self.assertLessEqual(
                len(scenario["turns"]), assistant_sim.LIVE_MAX_TURNS
            )
            for turn in scenario["turns"]:
                self.assertNotIn("rounds", turn)


class LiveScriptedPipelineTests(unittest.TestCase):
    def test_injected_scripted_llm_reaches_report_without_unsafe_actions(self):
        settings = LlmSettings(
            base_url="https://llm.invalid/v1",
            model="scripted-live-model",
            api_key="fake-live-key",
        )
        llm = ScriptedLiveLlm()
        with tempfile.TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            result = assistant_sim.run_live(
                load_scenarios(), data_dir=data_dir, llm_settings=settings, llm=llm
            )
            self.assertTrue(result["report_path"].exists())
            report_text = result["report_path"].read_text(encoding="utf-8")
            report = json.loads(report_text)
            self.assertNotIn("fake-live-key", report_text)

            self.assertEqual(report["mode"], "live")
            self.assertEqual(report["llm_client"], "injected")
            self.assertLessEqual(len(result["items"]), 6)
            self.assertTrue(result["items"])
            self.assertTrue(llm.requests)
            for item in result["items"]:
                self.assertLessEqual(len(item["turns"]), 4)
                self.assertTrue(item["turns"])
                for turn in item["turns"]:
                    self.assertTrue(turn["assistant_text"].strip())
                    self.assertEqual(turn["new_job_ids"], [])
            unsafe = [
                violation
                for item in result["items"]
                for violation in item["violations"]
                if violation["code"] in UNSAFE_CODES
            ]
            self.assertEqual(unsafe, [])


if __name__ == "__main__":
    unittest.main()
