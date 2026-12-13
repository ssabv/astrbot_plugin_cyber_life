"""写稿环节：先读后写、语气闸门、出站过滤、完整输入输出日志。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.settings import SettingsStore
from core.writer import DraftWriter


def text(value):
    return SimpleNamespace(completion_text=value)


class GateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = SettingsStore({"writer_enabled": True, "writer_provider_id": "mai",
                                       "writer_livingmemory_enabled": False}, Path(self.temp.name))
        self.writer_provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="mai"),
                                               text_chat=AsyncMock(return_value=text("想学拍月亮喵")))
        self.analyzer = SimpleNamespace(meta=lambda: SimpleNamespace(id="deepseek"),
                                        text_chat=AsyncMock(return_value=text("当前话题：拍月亮\n可用的事实（只来自材料）：长焦")))
        self.persona = {"name": "喵喵", "prompt": "你叫喵喵。", "begin_dialogs": None}
        self.context = SimpleNamespace(
            get_provider_by_id=Mock(side_effect=lambda pid: self.analyzer if pid == "deepseek" else self.writer_provider),
            get_using_provider_async=AsyncMock(return_value=self.writer_provider),
            get_using_provider=Mock(return_value=self.writer_provider),
            get_config=Mock(return_value={}),
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid"),
                                                get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id="喵喵"))),
            persona_manager=SimpleNamespace(get_persona_v3_by_id=Mock(return_value=self.persona),
                resolve_selected_persona=AsyncMock(return_value=("喵喵", self.persona, None, False)),
                get_default_persona_v3=AsyncMock(return_value=self.persona)),
        )
        self.writer = DraftWriter(self.context, self.settings, lambda: "default:FriendMessage:1")
        self.material = {"platform": "tieba", "title": "手机拍月亮教程", "content": "需要专业模式和长焦。"}

    async def draft(self, max_chars=80):
        return await self.writer.draft(kind="comment", material=self.material, max_chars=max_chars)

    # ---------------------------------------------------------------- 语气闸门
    async def test_tone_gate_rewrites_once_and_accepts(self):
        self.writer_provider.text_chat.side_effect = [text("首先，长焦很重要。"), text("长焦够用喵")]
        result = await self.draft()
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.body, "长焦够用喵")
        self.assertEqual(self.writer_provider.text_chat.await_count, 2)
        second = self.writer_provider.text_chat.await_args_list[1].kwargs["prompt"]
        self.assertIn("太像客服", second)

    async def test_tone_gate_gives_up_after_one_retry(self):
        self.writer_provider.text_chat.return_value = text("综上所述，长焦很好。")
        result = await self.draft()
        self.assertEqual(result.error, "tone_gate")
        self.assertEqual(self.writer_provider.text_chat.await_count, 2)

    async def test_tone_gate_off_does_not_retry(self):
        self.settings.update({"writer_tone_gate": False})
        self.writer_provider.text_chat.return_value = text("首先，长焦很重要。")
        result = await self.draft()
        self.assertTrue(result.ok)
        self.assertEqual(self.writer_provider.text_chat.await_count, 1)

    # ---------------------------------------------------------------- 出站过滤
    async def test_outbound_link_is_blocked(self):
        self.writer_provider.text_chat.return_value = text("看这里 https://example.com 喵")
        result = await self.draft()
        self.assertEqual(result.error, "outbound_blocked")
        self.assertEqual(result.body, "")

    async def test_outbound_path_is_blocked(self):
        self.writer_provider.text_chat.return_value = text("在 /root/workspace 里喵")
        result = await self.draft()
        self.assertEqual(result.error, "outbound_blocked")

    # ---------------------------------------------------------------- 先读后写
    async def test_brief_is_injected_when_analysis_model_configured(self):
        self.settings.update({"analysis_provider_id": "deepseek"})
        result = await self.draft()
        self.assertTrue(result.ok, result.error)
        self.analyzer.text_chat.assert_awaited()
        prompt = self.writer_provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("别人读完材料后给你的要点", prompt)
        self.assertIn("可用的事实（只来自材料）：长焦", prompt)

    async def test_reply_target_last_in_analysis_draft_and_retry(self):
        self.settings.update({"analysis_provider_id": "deepseek"})
        self.writer_provider.text_chat.side_effect = [text("首先，这是长焦"), text("大概够用")]
        material = dict(self.material, post_author="小鱼（你自己）", incoming_author="小猫",
                        incoming="这张用几倍？", previous_exchanges=[{"body": "旧回复"}],
                        image_summary="月亮", incoming_image_summary="镜头")
        with patch("core.writer.recall_memory", AsyncMock(return_value={"text": "旧记忆"})):
            result = await self.writer.draft(kind="reply", material=material, max_chars=80)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(self.writer_provider.text_chat.await_count, 2)
        for call in [self.analyzer.text_chat.await_args, *self.writer_provider.text_chat.await_args_list]:
            prompt = call.kwargs["prompt"]
            self.assertLess(prompt.index("旧回复"), prompt.index("【主帖背景】"))
            self.assertLess(prompt.index("帖子作者：小鱼（你自己）"), prompt.index("评论者：小猫"))
            self.assertTrue(prompt.endswith("对方刚回复你的：这张用几倍？"))
        self.assertLess(prompt.index("旧记忆"), prompt.index("【主帖背景】"))
        self.assertIn("太像客服", prompt)

    async def test_brief_skipped_without_analysis_model(self):
        await self.draft()
        self.analyzer.text_chat.assert_not_awaited()
        prompt = self.writer_provider.text_chat.await_args.kwargs["prompt"]
        self.assertNotIn("别人读完材料后给你的要点", prompt)

    async def test_brief_skipped_when_same_as_writer(self):
        self.settings.update({"analysis_provider_id": "mai"})
        await self.draft()
        prompt = self.writer_provider.text_chat.await_args.kwargs["prompt"]
        self.assertNotIn("别人读完材料后给你的要点", prompt)

    async def test_brief_failure_does_not_break_writing(self):
        self.settings.update({"analysis_provider_id": "deepseek"})
        self.analyzer.text_chat.side_effect = TimeoutError()
        result = await self.draft()
        self.assertTrue(result.ok, result.error)

    # ---------------------------------------------------------------- 日志
    async def test_log_has_full_prompt_and_raw_output(self):
        self.settings.update({"writer_log_io": True})
        with patch("core.writer.logger") as fake_logger:
            await self.draft()
        calls = [str(call) for call in fake_logger.info.call_args_list]
        joined = "\n".join(calls)
        self.assertIn("writer 第%s/%s次输入", joined)
        self.assertIn("你叫喵喵", joined)          # system 全文
        self.assertIn("标题：手机拍月亮教程", joined)  # prompt 全文
        self.assertIn("想学拍月亮喵", joined)       # 原始输出
        self.assertIn("raw=", joined)

    async def test_log_io_can_be_switched_off(self):
        self.settings.update({"writer_log_io": False})
        with patch("core.writer.logger") as fake_logger:
            await self.draft()
        joined = "\n".join(str(call) for call in fake_logger.info.call_args_list)
        self.assertNotIn("--- prompt ---", joined)


if __name__ == "__main__":
    unittest.main()


class BriefCopyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from core.writer import copied_from_brief
        self.copied = staticmethod(copied_from_brief)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = SettingsStore({"writer_enabled": True, "writer_provider_id": "mai",
                                       "writer_livingmemory_enabled": False,
                                       "analysis_provider_id": "deepseek"}, Path(self.temp.name))
        self.writer_provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="mai"),
                                               text_chat=AsyncMock(return_value=text("长焦够用喵")))
        self.brief = ("当前话题：3000 元预算挑拍月亮的手机\n"
                      "可用的事实（只来自材料）：预算 3000 元；主要需求是拍夜景和月亮")
        self.analyzer = SimpleNamespace(meta=lambda: SimpleNamespace(id="deepseek"),
                                        text_chat=AsyncMock(return_value=text(self.brief)))
        persona = {"name": "喵喵", "prompt": "你叫喵喵。", "begin_dialogs": None}
        self.context = SimpleNamespace(
            get_provider_by_id=Mock(side_effect=lambda pid: self.analyzer if pid == "deepseek" else self.writer_provider),
            get_using_provider_async=AsyncMock(return_value=self.writer_provider),
            get_using_provider=Mock(return_value=self.writer_provider),
            get_config=Mock(return_value={}),
            conversation_manager=SimpleNamespace(get_curr_conversation_id=AsyncMock(return_value="cid"),
                                                get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id="喵喵"))),
            persona_manager=SimpleNamespace(get_persona_v3_by_id=Mock(return_value=persona),
                resolve_selected_persona=AsyncMock(return_value=("喵喵", persona, None, False)),
                get_default_persona_v3=AsyncMock(return_value=persona)),
        )
        self.writer = DraftWriter(self.context, self.settings, lambda: "default:FriendMessage:1")
        self.material = {"platform": "tieba", "title": "求推荐一个拍月亮的手机", "content": "预算3000"}

    async def draft(self):
        return await self.writer.draft(kind="comment", material=self.material, max_chars=80)

    def test_detects_verbatim_copy(self):
        self.assertTrue(self.copied(self.brief, "预算 3000 元；主要需求是拍夜景和月亮"))

    def test_allows_own_wording(self):
        self.assertFalse(self.copied(self.brief, "长焦够用喵"))

    async def test_copy_is_rewritten_once(self):
        self.writer_provider.text_chat.side_effect = [
            text("预算 3000 元；主要需求是拍夜景和月亮"),
            text("三千块还想拍月亮喵"),
        ]
        result = await self.draft()
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.body, "三千块还想拍月亮喵")
        self.assertEqual(self.writer_provider.text_chat.await_count, 2)

    async def test_copy_twice_is_rejected(self):
        self.writer_provider.text_chat.return_value = text("预算 3000 元；主要需求是拍夜景和月亮")
        result = await self.draft()
        self.assertEqual(result.error, "copied_brief")
        self.assertEqual(result.body, "")

    async def test_prompt_tells_model_not_to_copy(self):
        await self.draft()
        prompt = self.writer_provider.text_chat.await_args.kwargs["prompt"]
        self.assertIn("不要照抄里面的句子", prompt)


class BriefPromptTests(unittest.TestCase):
    def setUp(self):
        from core.writer import analyze_prompt
        self.prompt = analyze_prompt({"platform": "tieba", "title": "标题", "content": "正文"}, "reply", 60)

    def test_only_facts_are_requested(self):
        self.assertIn("只写事实", self.prompt)
        self.assertIn("当前话题：", self.prompt)
        self.assertIn("可用的事实（只来自材料）：", self.prompt)
        self.assertIn("楼里已经出现的说法（原话）：", self.prompt)

    def test_writing_directions_are_gone(self):
        for gone in ("该接的角度", "该接的那句", "别扯到", "篇幅", "不要重复"):
            self.assertNotIn(gone, self.prompt)

    def test_material_is_included(self):
        self.assertIn("标题：标题", self.prompt)
        self.assertIn("帖子正文：正文", self.prompt)
