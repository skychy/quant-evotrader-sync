# -*- coding: utf-8 -*-
"""思考模型 max_tokens 用尽导致 JSON 半截时，仍需救回完整基因对象。"""
import unittest

from evolve import llm as EL
from evolve import token_guard as TG


class TestJsonSalvage(unittest.TestCase):
    def test_reasoning_budget_wide_enough(self):
        # 14B reasoning 会先吃掉同一份预算，1600 会把 content 截半
        self.assertGreaterEqual(TG.REASONING_MAX_TOKENS, 4096)

    def test_full_array_unchanged(self):
        text = '[{"name":"a","entry":{"type":"ema_cross"}},{"name":"b"}]'
        self.assertEqual(EL.extract_json(text), [
            {"name": "a", "entry": {"type": "ema_cross"}}, {"name": "b"}])

    def test_full_object_unchanged(self):
        text = '{"name":"a","entry":{"type":"ema_cross"}}'
        self.assertEqual(EL.extract_json(text)["name"], "a")

    def test_truncated_array_salvages_complete_elements(self):
        # 复刻线上 23:13 的失败样本：第二个对象写到 "sizi 被截断
        text = ('[{"name":"imp-ema-mid-trail","entry":{"type":"ema_cross",'
                '"params":{"fast":12,"slow":50}},"direction":"both",'
                '"exit":{"sl_pct":0.016,"tp_pct":0.055}},'
                '{"name":"imp-two","entry":{"type":"rsi_reversion","params":'
                '{"period":14,"lo":30,"hi":70}},"dire')
        out = EL.extract_json(text)
        self.assertIsInstance(out, list)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["name"], "imp-ema-mid-trail")
        self.assertEqual(out[0]["entry"]["params"]["fast"], 12)

    def test_truncated_object_salvages_first_complete_object(self):
        text = '{"name":"a","entry":{"type":"ema_cross"}}, {"name":"b","en'
        out = EL.extract_json(text)
        self.assertEqual(out["name"], "a")

    def test_markdown_wrapper_still_works(self):
        text = '```json\n[{"name":"a"}]\n```'
        self.assertEqual(EL.extract_json(text), [{"name": "a"}])

    def test_garbage_still_raises(self):
        with self.assertRaises(EL.LLMError):
            EL.extract_json("模型拒绝回答，请稍后再试")


if __name__ == "__main__":
    unittest.main()
