"""生成参数守门与模型 profile 的离线单元测试。"""
from __future__ import annotations

import unittest

from app.assistant_guards import (
    context_budget_issue,
    extract_user_constraints,
    style_dimensions,
    validate_generation_contract,
)
from app.assistant_model_profiles import detect_profile


class ContextBudgetTests(unittest.TestCase):
    def test_typical_300s_lyrics_fit_extended_context(self):
        lyrics = "\n".join(f"浴衣の袖が風に揺れて {index}" for index in range(40))
        issue = context_budget_issue(
            style="Japanese male rock ballad, 78 BPM, gritty male vocal, piano, strings",
            lyrics=lyrics,
            cot="full",
            duration_seconds=300,
            max_seq_tokens=16384,
        )
        self.assertIsNone(issue)

    def test_extremely_long_lyrics_are_rejected_with_shrink_hint(self):
        lyrics = "\n".join("这是一行很长的中文歌词用来占满上下文预算" for _ in range(320))
        issue = context_budget_issue(
            style="Chinese pop, female vocal, 90 BPM, warm piano",
            lyrics=lyrics,
            cot="full",
            duration_seconds=300,
            max_seq_tokens=16384,
        )
        self.assertIsNotNone(issue)
        self.assertIn("压缩", issue)
        self.assertIn("16384", issue)

    def test_cot_off_frees_context_for_long_lyrics(self):
        lyrics = "\n".join("这是一行很长的中文歌词用来占满上下文预算" for _ in range(320))
        issue = context_budget_issue(
            style="Chinese pop, female vocal, 90 BPM, warm piano",
            lyrics=lyrics,
            cot="off",
            duration_seconds=300,
            max_seq_tokens=16384,
        )
        self.assertIsNone(issue)

    def test_short_duration_frees_context(self):
        lyrics = "\n".join("这是一行很长的中文歌词用来占满上下文预算" for _ in range(320))
        issue = context_budget_issue(
            style="Chinese pop, female vocal, 90 BPM, warm piano",
            lyrics=lyrics,
            cot="full",
            duration_seconds=45,
            max_seq_tokens=16384,
        )
        self.assertIsNone(issue)


class GuardTests(unittest.TestCase):
    def test_valid_vocal_song_passes(self):
        issues, warnings = validate_generation_contract(
            lyrics="[Verse]\n第一行\n第二行\n第三行\n第四行\n[Chorus]\n第五行\n第六行\n第七行\n第八行",
            style="Chinese pop, warm piano, female vocal, Mandarin, soft, 128 bpm",
            cot="full",
            user_text="女声中文流行歌，BPM 128",
        )
        self.assertEqual(issues, [])
        self.assertEqual(warnings, [])

    def test_marker_only_vocal_song_is_rejected(self):
        issues, _ = validate_generation_contract(
            lyrics="[Intro]\n[Verse]\n[Chorus]\n[Outro]",
            style="Chinese pop, warm piano, female vocal, Mandarin, 120 bpm",
            cot="full",
            user_text="写一首中文流行歌",
        )
        self.assertTrue(any("只有段落标记" in item or "不能为空" in item for item in issues))

    def test_short_vocal_song_warns_but_passes(self):
        issues, warnings = validate_generation_contract(
            lyrics="[Verse]\n一\n二\n三\n[Chorus]\n四",
            style="piano ballad, soft vocal, Mandarin, 80 bpm",
            cot="full",
            user_text="钢琴抒情歌",
        )
        self.assertEqual(issues, [])
        self.assertTrue(any("仅 4 行" in item for item in warnings))

    def test_instrumental_with_body_is_rejected(self):
        issues, _ = validate_generation_contract(
            lyrics="[Intro]\n[Drop]\n有歌词",
            style="cinematic instrumental, ambient, 90 bpm",
            cot="full",
            user_text="纯器乐",
        )
        self.assertTrue(any("纯器乐" in item for item in issues))

    def test_instrumental_requires_full_cot(self):
        issues, _ = validate_generation_contract(
            lyrics="[Intro]\n[Drop]\n[Outro]",
            style="cinematic instrumental, ambient, 90 bpm",
            cot="off",
            user_text="纯器乐",
        )
        self.assertTrue(any("cot" in item and "full" in item for item in issues))

    def test_negated_female_voice_switches_to_male(self):
        constraints = extract_user_constraints("第 3 首不要女声了，改男声")
        self.assertEqual(constraints["gender"], "male")

    def test_negated_male_voice_switches_to_female(self):
        constraints = extract_user_constraints("这首不要男声，换成女声")
        self.assertEqual(constraints["gender"], "female")

    def test_removed_voice_without_replacement(self):
        constraints = extract_user_constraints("这版不要女声了")
        self.assertEqual(constraints["gender"], "")

    def test_chinese_style_is_rejected(self):
        issues, _ = validate_generation_contract(
            lyrics="[Verse]\n一\n[Chorus]\n二",
            style="回忆与成长",
            cot="full",
            user_text="写一首歌",
        )
        self.assertTrue(any("英文标签" in item for item in issues))

    def test_single_dimension_style_is_rejected(self):
        issues, _ = validate_generation_contract(
            lyrics="[Verse]\n一\n[Chorus]\n二",
            style="ballad",
            cot="full",
            user_text="写一首歌",
        )
        self.assertTrue(any("2 个维度" in item for item in issues))

    def test_user_constraints_are_enforced(self):
        issues, _ = validate_generation_contract(
            lyrics="[Verse]\n一\n[Chorus]\n二",
            style="synth pop, Mandarin, 120 bpm",
            cot="full",
            user_text="改成女声民谣，BPM 128",
        )
        text = "；".join(issues)
        self.assertIn("BPM 128", text)
        self.assertIn("女声", text)
        self.assertIn("民谣", text)

    def test_constraint_extraction(self):
        constraints = extract_user_constraints("女声民谣，BPM 128")
        self.assertEqual(constraints["bpms"], [128])
        self.assertEqual(constraints["gender"], "female")
        self.assertTrue(any(label == "民谣" for label, _tokens in constraints["genres"]))

    def test_style_dimensions(self):
        self.assertGreaterEqual(len(style_dimensions("city pop, female vocal, Mandarin, 100 bpm")), 4)
        self.assertEqual(len(style_dimensions("ballad")), 1)


class ProfileTests(unittest.TestCase):
    def test_glm_profile(self):
        profile = detect_profile("glm-4-flash")
        self.assertEqual(profile.name, "glm")
        self.assertIn("12 行正文", profile.addendum)

    def test_deepseek_has_no_addendum(self):
        self.assertEqual(detect_profile("deepseek-flash").addendum, "")

    def test_unknown_model_has_no_addendum(self):
        self.assertEqual(detect_profile("gpt-4o").addendum, "")

    def test_env_override_can_disable(self):
        self.assertEqual(detect_profile("glm-4-flash", override="none").addendum, "")


if __name__ == "__main__":
    unittest.main()
