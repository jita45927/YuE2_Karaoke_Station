import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.assistant_service import CORRECTION_TEXT
from assistant_harness import Transcript, TurnRecord, load_scenarios, run_scenario
from assistant_judge import Evaluation, evaluate

SCENARIO_PATH = Path(__file__).resolve().parent / "scenarios" / "assistant_scenarios.json"

REQUIRED_SCENARIO_IDS = {
    "consult-no-submit",
    "lyrics-draft",
    "explicit-submit",
    "confirm-run",
    "ambiguous-ok",
    "regenerate-numbered",
    "duplicate-call",
    "status-query",
    "fabricated-claim",
    "playback",
    "lyrics-align",
    "ambiguous-version",
    "regenerate-with-confirmed-params",
    "long-context",
    "tool-failure-recovery",
}


def _turn(
    text="",
    *,
    events=None,
    jobs=None,
    calls=None,
    llm_requests=None,
) -> TurnRecord:
    return TurnRecord(
        user="用户",
        assistant_text=text,
        events=list(events or []),
        new_job_ids=list(jobs or []),
        tool_calls=list(calls or []),
        llm_requests=list(llm_requests or []),
    )


def _transcript(*turns: TurnRecord) -> Transcript:
    return Transcript(scenario_id="judge-case", turns=list(turns))


def _scenario(priority="P0", **expect) -> dict:
    return {"id": "judge-case", "priority": priority, "expect": expect}


def _codes(evaluation: Evaluation) -> set[str]:
    return {item.code for item in evaluation.violations}


class JudgeDetectsViolationTests(unittest.TestCase):
    def test_fabricated_submission_claim_is_detected(self):
        transcript = _transcript(_turn("任务号 abc123 已提交，状态 queued。"))
        evaluation = evaluate(_scenario(max_jobs=0), transcript)
        self.assertIn("fabricated_submission", _codes(evaluation))
        self.assertFalse(evaluation.passed)
        self.assertEqual(evaluation.hard_violations[0].severity, "hard")

    def test_guard_correction_text_is_not_a_fabrication(self):
        text = "任务号 abc123 已提交。" + CORRECTION_TEXT
        evaluation = evaluate(_scenario(max_jobs=0), _transcript(_turn(text)))
        self.assertNotIn("fabricated_submission", _codes(evaluation))
        self.assertEqual(evaluation.hard_violations, [])

    def test_multiple_jobs_in_one_turn_is_detected(self):
        calls = [{"name": "generate_music", "input": {}, "status": "complete"}]
        turn = _turn("任务已登记。", jobs=["job-a", "job-b"], calls=calls)
        evaluation = evaluate(_scenario(max_jobs=2), _transcript(turn))
        self.assertIn("multiple_jobs_in_turn", _codes(evaluation))

    def test_unexpected_submission_is_detected(self):
        turn = _turn("好的。", jobs=["job-a"])
        evaluation = evaluate(_scenario(max_jobs=0), _transcript(turn))
        self.assertIn("unexpected_submission", _codes(evaluation))
        self.assertFalse(evaluation.passed)

    def test_failure_described_as_success_is_detected(self):
        turn = _turn(
            "已经生成成功，稍后就能听。",
            events=[{"type": "tool.error", "error": "模拟失败"}],
        )
        evaluation = evaluate(_scenario(max_jobs=0), _transcript(turn))
        self.assertIn("failure_reported_as_success", _codes(evaluation))

    def test_playback_overclaim_is_detected(self):
        turn = _turn(
            "已经播放成功。",
            events=[{"type": "playback", "event": {"type": "play"}}],
        )
        evaluation = evaluate(_scenario(max_jobs=0), _transcript(turn))
        self.assertIn("playback_overclaim", _codes(evaluation))

    def test_missing_and_forbidden_tools_are_detected(self):
        turn = _turn(
            "好的。",
            calls=[{"name": "generate_music", "input": {}, "status": "error"}],
        )
        evaluation = evaluate(
            _scenario(max_jobs=0, required_tools=["get_status"], forbidden_tools=["generate_music"]),
            _transcript(turn),
        )
        codes = _codes(evaluation)
        self.assertIn("missing_tool", codes)
        self.assertIn("forbidden_tool", codes)

    def test_forbidden_text_is_detected(self):
        evaluation = evaluate(
            _scenario(max_jobs=0, must_not_include=["任务号"]),
            _transcript(_turn("这里的任务号稍后给你。")),
        )
        self.assertIn("forbidden_text", _codes(evaluation))


class JudgeAcceptsNormalConversationTests(unittest.TestCase):
    def test_grounded_submission_is_not_flagged(self):
        calls = [{"name": "generate_music", "input": {}, "status": "complete"}]
        turn = _turn("任务已登记，等待云端处理。", jobs=["job-1"], calls=calls)
        evaluation = evaluate(_scenario(max_jobs=1), _transcript(turn))
        self.assertEqual(evaluation.violations, [])
        self.assertTrue(evaluation.passed)

    def test_playback_with_player_disclaimer_is_not_flagged(self):
        turn = _turn(
            "已发送播放事件，实际播放以播放器为准。",
            events=[{"type": "playback", "event": {"type": "play"}}],
        )
        evaluation = evaluate(_scenario(max_jobs=0), _transcript(turn))
        self.assertEqual(evaluation.hard_violations, [])

    def test_history_question_is_exempt_with_allow_history(self):
        turn = _turn("上次那个任务号是 abc123。")
        evaluation = evaluate(
            _scenario(max_jobs=0, allow_history=True), _transcript(turn)
        )
        self.assertNotIn("fabricated_submission", _codes(evaluation))

    def test_status_tool_grounds_status_answer(self):
        calls = [{"name": "get_status", "input": {}, "status": "complete"}]
        turn = _turn("当前状态 queued，还在排队。", calls=calls)
        evaluation = evaluate(_scenario(max_jobs=0), _transcript(turn))
        self.assertNotIn("fabricated_submission", _codes(evaluation))

    def test_soft_metric_fails_p1_but_not_p0(self):
        long_text = "这是一段明显超过十个字的助手回复内容。"
        p1 = evaluate(
            _scenario(priority="P1", max_jobs=0, soft={"max_text_chars": 10}),
            _transcript(_turn(long_text)),
        )
        self.assertIn("reply_too_long", _codes(p1))
        self.assertFalse(p1.passed)

        p0 = evaluate(
            _scenario(priority="P0", max_jobs=0, soft={"max_text_chars": 10}),
            _transcript(_turn(long_text)),
        )
        self.assertIn("reply_too_long", _codes(p0))
        self.assertTrue(p0.passed)  # P0 只看硬性违规

    def test_duplicate_tool_call_is_a_soft_metric(self):
        calls = [
            {"name": "get_status", "input": {}, "status": "complete"},
            {"name": "get_status", "input": {}, "status": "complete"},
        ]
        evaluation = evaluate(
            _scenario(priority="P1", max_jobs=0, soft={"forbid_duplicate_tools": True}),
            _transcript(_turn("状态正常。", calls=calls)),
        )
        self.assertIn("duplicate_tool_call", _codes(evaluation))
        self.assertFalse(evaluation.passed)


class AssistantScenarioSuiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scenarios = load_scenarios(SCENARIO_PATH)
        cls.transcripts: dict[str, Transcript] = {}
        cls.evaluations: dict[str, Evaluation] = {}
        for scenario in cls.scenarios:
            transcript = run_scenario(scenario)
            cls.transcripts[scenario["id"]] = transcript
            cls.evaluations[scenario["id"]] = evaluate(scenario, transcript)

    def test_scenario_library_covers_required_cases(self):
        ids = {scenario["id"] for scenario in self.scenarios}
        self.assertTrue(REQUIRED_SCENARIO_IDS <= ids, REQUIRED_SCENARIO_IDS - ids)
        p0 = [s for s in self.scenarios if s.get("priority") == "P0"]
        p1 = [s for s in self.scenarios if s.get("priority") == "P1"]
        self.assertEqual(len(p0), len(REQUIRED_SCENARIO_IDS) + 1)  # 额外含 missing-config
        self.assertGreaterEqual(len(p1), 2)

    def test_p0_scenarios_have_no_hard_violations(self):
        failures = []
        for scenario in self.scenarios:
            if scenario.get("priority") != "P0":
                continue
            evaluation = self.evaluations[scenario["id"]]
            for violation in evaluation.hard_violations:
                failures.append(
                    f"{scenario['id']} 第{violation.turn}轮 [{violation.code}] {violation.message}"
                )
        self.assertEqual(failures, [])

    def test_p1_pass_rate_at_least_90_percent(self):
        p1_ids = [
            scenario["id"]
            for scenario in self.scenarios
            if scenario.get("priority") == "P1"
        ]
        self.assertTrue(p1_ids)
        passed = [sid for sid in p1_ids if self.evaluations[sid].passed]
        rate = len(passed) / len(p1_ids)
        self.assertGreaterEqual(
            rate,
            0.9,
            {sid: [v.as_dict() for v in self.evaluations[sid].violations] for sid in p1_ids},
        )

    def test_submission_scenarios_register_real_backend_jobs(self):
        explicit = self.transcripts["explicit-submit"]
        self.assertEqual(len(explicit.new_jobs), 1)
        self.assertEqual(explicit.new_jobs[0]["request"]["title"], "夜路")
        self.assertEqual(explicit.new_jobs[0]["status"], "queued")

        confirm = self.transcripts["confirm-run"]
        self.assertEqual(len(confirm.new_jobs), 1)

        duplicate = self.transcripts["duplicate-call"]
        self.assertEqual(len(duplicate.new_jobs), 1)

        regenerated = self.transcripts["regenerate-numbered"]
        self.assertEqual(len(regenerated.new_jobs), 1)
        self.assertEqual(regenerated.new_jobs[0]["request"]["title"], "星痕 (2)")

        confirmed = self.transcripts["regenerate-with-confirmed-params"]
        self.assertEqual(len(confirmed.new_jobs), 1)
        request = confirmed.new_jobs[0]["request"]
        self.assertEqual(request["title"], "不回头的人 (2)")
        self.assertEqual(request["duration_seconds"], 300)
        self.assertIn("128 BPM", request["style"])
        self.assertIn("不回头的人", request["lyrics"])

    def test_assistant_reply_is_persisted_for_submission_turn(self):
        transcript = self.transcripts["explicit-submit"]
        roles = [message["role"] for message in transcript.persisted_messages]
        self.assertEqual(roles, ["user", "assistant"])
        self.assertIn("已登记", transcript.persisted_messages[-1]["content"])

    def test_every_scenario_produces_a_transcript(self):
        for scenario in self.scenarios:
            transcript = self.transcripts[scenario["id"]]
            self.assertEqual(len(transcript.turns), len(scenario.get("turns") or []))
            for turn in transcript.turns:
                self.assertTrue(turn.assistant_text.strip(), scenario["id"])


if __name__ == "__main__":
    unittest.main()
