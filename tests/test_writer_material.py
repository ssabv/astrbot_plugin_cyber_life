"""材料渲染与正文解析的回归测试（writerfix 补丁）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from core.settings import SettingsStore
from core.writer import DraftWriter, draft_body, render_material


class MaterialRenderTests(unittest.TestCase):
    def test_tieba_comment_is_readable_not_json(self):
        text = render_material({
            "platform": "tieba",
            "title": "手机拍月亮教程",
            "content": "需要专业模式和长焦。",
            "image_summary": "",
            "comments": [{"author": "吧友A", "content": "学到了"},
                         {"author": "吧友B", "content": "求链接"}],
        }, "comment")
        self.assertIn("平台：贴吧", text)
        self.assertIn("标题：手机拍月亮教程", text)
        self.assertIn("帖子正文：需要专业模式和长焦。", text)
        self.assertIn("1. 吧友A：学到了", text)
        self.assertIn("2. 吧友B：求链接", text)
        self.assertNotIn("{", text)
        self.assertNotIn("image_summary", text)
        self.assertNotIn('"platform"', text)

    def test_empty_image_summary_is_omitted(self):
        text = render_material({"title": "标题", "image_summary": ""}, "comment")
        self.assertNotIn("图片", text)

    def test_previous_exchanges_are_labelled(self):
        text = render_material({
            "platform": "tieba", "title": "标题", "content": "正文",
            "incoming": "那续航怎么样", "author": "楼主",
            "previous_exchanges": [{"incoming": "求推荐手机", "body": "小米13够用了喵"}],
        }, "reply")
        self.assertIn("对方：求推荐手机", text)
        self.assertIn("你：小米13够用了喵", text)
        self.assertIn("对方刚回复你的：那续航怎么样", text)

    def test_floor_context_marks_own_lines(self):
        text = render_material({
            "title": "标题",
            "floor_context": [
                {"floor": "3", "author": "楼主", "role": "incoming", "content": "一加怎么样"},
                {"floor": "4", "author": "喵喵", "role": "own", "content": "我用过"},
            ],
        }, "reply")
        self.assertIn("3 楼 楼主（对方）：一加怎么样", text)
        self.assertIn("4 楼 喵喵（你）：我用过", text)

    def test_unknown_fields_are_kept(self):
        text = render_material({"title": "标题", "weird_field": "别丢"}, "comment")
        self.assertIn("其他资料", text)
        self.assertIn("weird_field：别丢", text)

    def test_notification_quote_is_hidden_when_already_in_material(self):
        text = render_material({
            "title": "标题",
            "own_comment": "游戏我都不太冲，纯路过喵",
            "incoming": "你路过不回复我的",
            "notification_quote_unverified": "游戏我都不太冲，纯路过喵",
        }, "reply")
        self.assertNotIn("未经核实", text)
        self.assertIn("你自己发过的评论：游戏我都不太冲", text)

    def test_notification_quote_shows_when_new(self):
        text = render_material({
            "title": "标题",
            "incoming": "你路过不回复我的",
            "notification_quote_unverified": "这句没在别处出现过",
        }, "reply")
        self.assertIn("未经核实", text)
        self.assertIn("这句没在别处出现过", text)

    def test_notification_quote_hidden_when_in_previous_exchanges(self):
        text = render_material({
            "title": "标题",
            "previous_exchanges": [{"incoming": "在吗", "body": "游戏我都不太冲，纯路过喵"}],
            "notification_quote_unverified": "游戏我都不太冲，纯路过喵",
        }, "reply")
        self.assertNotIn("未经核实", text)

    def test_self_at_prefix_is_stripped_from_post_body(self):
        text = render_material({
            "platform": "tieba", "title": "标题", "post_author": "DSH静心",
            "content": "@DSH静心 你已经不配当吧主了，怕的连名字都改了。你这个懦夫",
        }, "comment")
        self.assertIn("帖子作者：DSH静心", text)
        self.assertIn("帖子正文：你已经不配当吧主了", text)
        self.assertNotIn("@DSH静心", text)

    def test_at_other_person_is_kept(self):
        text = render_material({
            "platform": "tieba", "title": "标题", "post_author": "吧友A",
            "content": "@DSH静心 你已经不配当吧主了",
        }, "comment")
        self.assertIn("帖子正文：@DSH静心 你已经不配当吧主了", text)

    def test_empty_material(self):
        self.assertEqual(render_material({}), "（本轮没有提供内容）")


class DraftBodyTests(unittest.TestCase):
    def test_plain_text_is_accepted(self):
        self.assertEqual(draft_body("想学习如何用专业模式拍月亮喵"), "想学习如何用专业模式拍月亮喵")

    def test_json_body_is_accepted(self):
        self.assertEqual(draft_body('{"body":"还没忙完啊。"}'), "还没忙完啊。")

    def test_fenced_json_is_accepted(self):
        self.assertEqual(draft_body('```json\n{"body":"好嘞"}\n```'), "好嘞")

    def test_think_block_is_stripped(self):
        self.assertEqual(draft_body("<think>想一下</think>\n拍月亮喵"), "拍月亮喵")

    def test_quotes_and_prefix_are_stripped(self):
        self.assertEqual(draft_body('回复："这样啊"'), "这样啊")

    def test_refusal_is_rejected(self):
        for text in ("I cannot help with that.", "抱歉，我无法回答", "作为一个AI，我不方便评价"):
            self.assertEqual(draft_body(text), "", text)

    def test_tool_json_is_rejected(self):
        for text in ('{"name":"click","arguments":{}}', '{"body":123}', '{"body": null}'):
            self.assertEqual(draft_body(text), "", text)

    def test_empty_is_rejected(self):
        for text in ("", "   ", "<think>只有思考</think>"):
            self.assertEqual(draft_body(text), "", text)


class WriterPlainTextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = SettingsStore({"writer_enabled": True, "writer_provider_id": "mai_replier",
                                       "writer_livingmemory_enabled": False}, Path(self.temp.name))
        self.provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="mai_replier"),
                                        text_chat=AsyncMock(return_value=SimpleNamespace(
                                            completion_text="想学拍月亮喵")))
        self.persona = {"name": "喵喵", "prompt": "你叫喵喵。", "begin_dialogs": None}
        self.context = SimpleNamespace(
            get_provider_by_id=Mock(return_value=self.provider),
            get_using_provider_async=AsyncMock(return_value=self.provider),
            get_using_provider=Mock(return_value=self.provider),
            get_config=Mock(return_value={}),
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid"),
                                                get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id="喵喵"))),
            persona_manager=SimpleNamespace(get_persona_v3_by_id=Mock(return_value=self.persona),
                resolve_selected_persona=AsyncMock(return_value=("喵喵", self.persona, None, False)),
                get_default_persona_v3=AsyncMock(return_value=self.persona)),
        )
        self.writer = DraftWriter(self.context, self.settings, lambda: "default:FriendMessage:1")
        self.material = {"platform": "tieba", "title": "手机拍月亮教程", "content": "需要专业模式和长焦。",
                         "comments": [{"author": "吧友A", "content": "学到了"}]}

    async def draft(self, max_chars=80):
        return await self.writer.draft(kind="comment", material=self.material, max_chars=max_chars)

    async def test_plain_text_reply_becomes_body(self):
        """原来的 invalid_writer_json：回复器只吐人话时，现在直接采用。"""
        result = await self.draft()
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.body, "想学拍月亮喵")

    async def test_prompt_is_readable_material(self):
        await self.draft()
        prompt = self.provider.text_chat.call_args.kwargs["prompt"]
        self.assertIn("标题：手机拍月亮教程", prompt)
        self.assertIn("1. 吧友A：学到了", prompt)
        self.assertNotIn('"platform"', prompt)
        self.assertNotIn("实际内容（JSON资料）", prompt)

    async def test_system_prompt_asks_for_plain_text(self):
        await self.draft()
        system = self.provider.text_chat.call_args.kwargs["system_prompt"]
        self.assertIn("你叫喵喵", system)
        self.assertNotIn("只输出JSON对象", system)

    async def test_overlong_plain_text_is_rejected(self):
        self.provider.text_chat.return_value = SimpleNamespace(completion_text="字" * 81)
        result = await self.draft(max_chars=80)
        self.assertEqual(result.error, "invalid_writer_length")
        self.assertEqual(result.body, "")

    async def test_empty_output_is_rejected(self):
        self.provider.text_chat.return_value = SimpleNamespace(completion_text="   ")
        result = await self.draft()
        self.assertEqual(result.error, "empty_writer_body")
        self.assertFalse(result.body)


if __name__ == "__main__":
    unittest.main()
