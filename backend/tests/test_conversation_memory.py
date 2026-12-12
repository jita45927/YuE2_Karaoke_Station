import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.assistant_context import extract_preferences, format_memory
from app.conversation_store import ConversationStore


class PreferenceExtractionTests(unittest.TestCase):
    def test_explicit_persistent_preferences(self):
        updates = extract_preferences("以后都用中文女声，固定 240 秒，不要电音")
        self.assertEqual(updates["language"], "中文")
        self.assertEqual(updates["vocal_gender"], "女声")
        self.assertEqual(updates["duration"], "240 秒")
        self.assertEqual(updates["avoid"], "电音")

    def test_one_off_request_does_not_create_language_memory(self):
        updates = extract_preferences("这次写一首英文歌")
        self.assertEqual(updates, {})

    def test_memory_block_is_compact(self):
        text = format_memory(
            [
                {"key": "language", "value": "中文"},
                {"key": "vocal_gender", "value": "女声"},
                {"key": "unknown", "value": "忽略"},
            ]
        )
        self.assertIn("语言=中文", text)
        self.assertIn("人声=女声", text)
        self.assertNotIn("忽略", text)


class ConversationMemoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = ConversationStore(Path(self.temporary.name))
        self.conversation = self.store.create("测试")
        self.conversation_id = self.conversation["id"]

    def tearDown(self):
        self.temporary.cleanup()

    def test_merge_overwrites_same_key(self):
        self.store.merge_memory(self.conversation_id, {"vocal_gender": "女声"})
        self.store.merge_memory(self.conversation_id, {"vocal_gender": "男声"})
        facts = self.store.get_memory(self.conversation_id)["facts"]
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["value"], "男声")

    def test_clear_memory_keeps_conversation(self):
        self.store.merge_memory(self.conversation_id, {"language": "中文"})
        self.assertTrue(self.store.clear_memory(self.conversation_id))
        self.assertEqual(self.store.get_memory(self.conversation_id)["facts"], [])
        self.assertIsNotNone(self.store.get(self.conversation_id))

    def test_missing_conversation_raises(self):
        with self.assertRaises(LookupError):
            self.store.get_memory("missing")


if __name__ == "__main__":
    unittest.main()
