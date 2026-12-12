import json
import unittest

from app.assistant_context import (
    HELP_SUMMARY,
    build_context,
    detect_help_intent,
    estimate_tokens,
)
from app.assistant_service import API_ONLY_PROMPT
from app.assistant_tool_schemas import TOOL_SCHEMAS


class HelpIntentTests(unittest.TestCase):
    def test_generation_request_is_not_help(self):
        self.assertFalse(detect_help_intent("生成一首中文女声摇滚，300 秒"))
        self.assertFalse(detect_help_intent("生成失败的那首歌再生成一次"))
        self.assertFalse(detect_help_intent("帮我改一下歌词"))

    def test_help_questions_are_detected(self):
        self.assertTrue(detect_help_intent("DeepSeek API 在哪里设置"))
        self.assertTrue(detect_help_intent("本地生成失败日志在哪"))
        self.assertTrue(detect_help_intent("怎么安装"))
        self.assertTrue(detect_help_intent("这个软件支持什么功能"))


class ContextBuildTests(unittest.TestCase):
    def test_generation_context_uses_summary_not_full_help(self):
        plan = build_context(
            system_prompt="system",
            extra_system=[],
            help_text=HELP_SUMMARY,
            knowledge="",
            jobs_context="",
            history=[{"role": "user", "content": "生成一首歌"}],
            tool_tokens=100,
        )
        help_sections = [s for s in plan.sections if s.name == "help"]
        self.assertEqual(help_sections[0].text, HELP_SUMMARY)
        self.assertLess(plan.total_tokens, 300)

    def test_help_context_can_use_full_help(self):
        full_help = "帮助" * 2000
        plan = build_context(
            system_prompt="system",
            extra_system=[],
            help_text=full_help,
            knowledge="",
            jobs_context="",
            history=[{"role": "user", "content": "在哪里设置"}],
            tool_tokens=100,
            help_full=True,
        )
        self.assertEqual([s for s in plan.sections if s.name == "help"][0].text, full_help)

    def test_budget_trims_history_but_keeps_current_user(self):
        history = [
            {"role": "user", "content": "旧问题" * 2000},
            {"role": "assistant", "content": "旧回答" * 2000},
            {"role": "user", "content": "当前问题"},
        ]
        plan = build_context(
            system_prompt="system",
            extra_system=[],
            help_text=HELP_SUMMARY,
            knowledge="",
            jobs_context="",
            history=history,
            tool_tokens=100,
            max_tokens=800,
        )
        self.assertIn("history", plan.truncated)
        self.assertLessEqual(plan.total_tokens, 800)
        self.assertEqual(plan.messages[-1]["content"], "当前问题")

    def test_help_downgraded_when_still_over_budget(self):
        history = [{"role": "user", "content": "当前问题"}]
        plan = build_context(
            system_prompt="system",
            extra_system=[],
            help_text="帮助" * 3000,
            knowledge="",
            jobs_context="",
            history=history,
            tool_tokens=100,
            max_tokens=500,
            help_full=True,
        )
        self.assertIn("help", plan.truncated)
        self.assertEqual([s for s in plan.sections if s.name == "help"][0].text, HELP_SUMMARY)

    def test_usage_contains_section_breakdown(self):
        plan = build_context(
            system_prompt="system",
            extra_system=["extra"],
            help_text=HELP_SUMMARY,
            knowledge="knowledge",
            jobs_context="jobs",
            history=[{"role": "user", "content": "hi"}],
            memory="memory",
            tool_tokens=120,
        )
        usage = plan.usage()
        for key in (
            "system_tokens",
            "tool_tokens",
            "knowledge_tokens",
            "jobs_tokens",
            "history_tokens",
            "memory_tokens",
            "total_tokens",
            "truncated",
        ):
            self.assertIn(key, usage)
        self.assertEqual(usage["tool_tokens"], 120)
        self.assertEqual(usage["total_tokens"], plan.total_tokens)

    def test_estimate_tokens_handles_mixed_text(self):
        self.assertGreater(estimate_tokens("中文歌词"), 0)
        self.assertGreater(estimate_tokens("english lyrics"), 0)
        self.assertEqual(estimate_tokens(""), 0)

    def test_fixed_generation_context_is_below_old_baseline(self):
        # 改造前：系统提示 8,043 + 工具 2,172 ≈ 10,215 token
        tools = estimate_tokens(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
        fixed = estimate_tokens(API_ONLY_PROMPT) + tools + estimate_tokens(HELP_SUMMARY)
        self.assertLess(tools, 1500)
        self.assertLess(fixed, 7500)


if __name__ == "__main__":
    unittest.main()
