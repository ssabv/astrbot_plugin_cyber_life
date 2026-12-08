"""工具化读帖（模型自己调 tieba_list / tieba_thread / tieba_pick）的测试。"""
from __future__ import annotations

import copy
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from core.manual_actions import ManualActions
from core.settings import SettingsStore
from core.tieba_read import floor_material
from core.tieba_tools import ReadAgent, read_prompt


class FakeFunctionTool:
    def __init__(self, name, description, parameters, handler=None):
        self.name, self.description, self.parameters, self.handler = name, description, parameters, handler


class FakeToolSet:
    def __init__(self):
        self.tools = []

    def add_tool(self, tool):
        self.tools.append(tool)

    def get_tool(self, name):
        return next((tool for tool in self.tools if tool.name == name), None)


class FakeSegment:
    def __init__(self, content=None, tool_calls=None, tool_call_id=None):
        self.content, self.tool_calls, self.tool_call_id = content, tool_calls, tool_call_id


class FakeResult:
    def __init__(self, tool_calls_info=None, tool_calls_result=None):
        self.tool_calls_info, self.tool_calls_result = tool_calls_info, tool_calls_result


def tool_call(*names, args=None):
    args = args or [{} for _ in names]
    return types.SimpleNamespace(completion_text="", tools_call_name=list(names),
                                 tools_call_args=args,
                                 tools_call_ids=[f"call_{index}" for index in range(len(names))])


def final(text=""):
    return types.SimpleNamespace(completion_text=text, tools_call_name=[], tools_call_args=[],
                                 tools_call_ids=[])


class ScriptedProvider:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            return final("没有更多剧本了")
        return self.responses.pop(0)


def make_thread(tid="123", title="今天又加班", floors=6, author_id="99"):
    posts = [{"pid": "100", "floor": "1", "author_id": author_id, "author": "楼主",
              "content": "加班到现在，真累"}]
    for index in range(2, floors + 1):
        posts.append({"pid": str(100 + index), "floor": str(index), "author_id": str(40 + index),
                      "author": f"吧友{index}", "content": f"第{index}楼说的话"})
    return {"tid": tid, "fid": "77", "forum": "大肥鱼", "title": title, "body": "加班到现在，真累",
            "author_id": author_id, "url": f"https://tieba.baidu.com/p/{tid}", "posts": posts,
            "reply_num": "20"}


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patch_tools = patch("core.tieba_tools._load_tool_classes",
                                 return_value=(FakeFunctionTool, FakeToolSet))
        self.patch_tools.start()
        self.addCleanup(self.patch_tools.stop)
        self.patch_results = patch("core.tieba_tools._load_result_classes",
                                   return_value=(FakeSegment, FakeSegment, FakeResult))
        self.patch_results.start()
        self.addCleanup(self.patch_results.stop)
        self.session = types.SimpleNamespace(
            latest_threads=AsyncMock(return_value=[
                {"tid": "9", "created_at": 300, "forum": "大肥鱼", "title": "cy", "reply_num": 3},
                {"tid": "123", "created_at": 200, "forum": "大肥鱼", "title": "加班帖", "reply_num": 20},
            ]),
            thread=AsyncMock(side_effect=lambda tid, **kw: copy.deepcopy(make_thread(tid=tid))),
            floor_comments=AsyncMock(return_value=[{"author": "吧友", "content": "同感"}]),
        )
        self.agent = ReadAgent(self.session, allowed=["大肥鱼"], max_threads=2)

    def test_toolset_exposes_four_tools(self):
        names = [tool.name for tool in self.agent.toolset().tools]
        self.assertEqual(names, ["tieba_list", "tieba_thread", "tieba_floor", "tieba_pick"])

    async def test_list_drops_water_posts_and_sorts_by_reply_range(self):
        payload = json.loads(await self.agent.dispatch("tieba_list", {}))
        self.assertTrue(payload["ok"])
        self.assertEqual([row["tid"] for row in payload["threads"]], ["123"])

    async def test_thread_returns_whole_page_of_floors(self):
        payload = json.loads(await self.agent.dispatch("tieba_thread", {"tid": "123"}))
        self.assertEqual(payload["floors"][0]["floor"], "2")
        self.assertEqual(payload["floors"][-1]["floor"], "6")

    async def test_pick_requires_a_read_thread(self):
        payload = json.loads(await self.agent.dispatch("tieba_pick", {"tid": "123"}))
        self.assertFalse(payload["ok"])
        self.assertIsNone(self.agent.picked)
        await self.agent.dispatch("tieba_thread", {"tid": "123"})
        payload = json.loads(await self.agent.dispatch("tieba_pick", {"tid": "123", "reason": "能接"}))
        self.assertTrue(payload["ok"])
        self.assertEqual(self.agent.picked["tid"], "123")

    async def test_thread_read_limit(self):
        await self.agent.dispatch("tieba_thread", {"tid": "123"})
        await self.agent.dispatch("tieba_thread", {"tid": "456"})
        payload = json.loads(await self.agent.dispatch("tieba_thread", {"tid": "789"}))
        self.assertFalse(payload["ok"])
        self.assertIn("上限", payload["error"])

    async def test_unknown_tool_is_reported_not_raised(self):
        payload = json.loads(await self.agent.dispatch("tieba_delete", {}))
        self.assertFalse(payload["ok"])

    async def test_loop_feeds_tool_results_back_and_stops_on_pick(self):
        provider = ScriptedProvider([
            tool_call("tieba_list"),
            tool_call("tieba_thread", args=[{"tid": "123"}]),
            tool_call("tieba_pick", args=[{"tid": "123", "reason": "能接一句"}]),
        ])
        picked, _ = await self.agent.run(provider, read_prompt(2, []), "system")
        self.assertEqual(picked["tid"], "123")
        self.assertEqual(len(provider.calls), 3)
        self.assertIn("func_tool", provider.calls[0])
        self.assertIsInstance(provider.calls[1]["tool_calls_result"], FakeResult)
        self.assertEqual(provider.calls[1]["prompt"], "")

    async def test_provider_without_tool_support_returns_none(self):
        provider = ScriptedProvider([final("我不会用工具")])
        picked, text = await self.agent.run(provider, read_prompt(2, []), "system")
        self.assertIsNone(picked)
        self.assertEqual(text, "我不会用工具")

    async def test_floor_tool_uses_session_reader(self):
        payload = json.loads(await self.agent.dispatch("tieba_floor", {"tid": "123", "pid": "100"}))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["comments"][0]["content"], "同感")


class ToolReadIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = SettingsStore({"writer_enabled": True, "platforms": ["tieba"],
                                       "tieba_forums": ["大肥鱼"]}, self.root)
        self.storage = self.root / "fixture.storage.json"
        self.storage.write_text("fixture-session", encoding="utf-8")
        self.stats = types.SimpleNamespace(seen_posts=[], comments=0, replies=0,
                                           next_comment_at="future", next_reply_at="future")
        self.provider = ScriptedProvider([
            tool_call("tieba_list"),
            tool_call("tieba_thread", args=[{"tid": "123"}]),
            tool_call("tieba_pick", args=[{"tid": "123", "reason": "有人没答上", "focus": "续航"}]),
        ])
        self.llm = types.SimpleNamespace(available=True, provider=Mock(return_value=self.provider),
                                         complete=AsyncMock(return_value="值得：是"))
        self.engine = types.SimpleNamespace(
            settings=self.settings,
            accounts=types.SimpleNamespace(active_account=lambda platform: types.SimpleNamespace(
                name="default", status="logged_in")),
            browser=types.SimpleNamespace(
                takeovers=types.SimpleNamespace(has_account=Mock(return_value=False)),
                storage_path=lambda *args: self.storage,
                submit_tieba=AsyncMock(return_value={"ok": True, "id": "200", "verified": True, "message": ""}),
            ),
            llm=self.llm, writer=types.SimpleNamespace(draft=AsyncMock()), _busy=False,
            history=[], save=Mock(), stats=lambda: self.stats,
        )
        self.actions = ManualActions(self.engine, self.root)
        self.session = types.SimpleNamespace(
            identity=AsyncMock(return_value="42"),
            thread=AsyncMock(side_effect=lambda tid, **kw: copy.deepcopy(make_thread(tid=tid))),
            latest_threads=AsyncMock(return_value=[
                {"tid": "123", "created_at": 200, "forum": "大肥鱼", "title": "加班帖", "reply_num": 20}]),
            inbox=AsyncMock(return_value=[]), submit=AsyncMock(return_value="200"),
            floor_comments=AsyncMock(return_value=[]),
        )
        for target, value in (("core.tieba_tools._load_tool_classes", (FakeFunctionTool, FakeToolSet)),
                              ("core.tieba_tools._load_result_classes", (FakeSegment, FakeSegment, FakeResult))):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_prepare_returns_tool_selection_with_whole_page(self):
        selected = await self.actions.prepare(self.session, "comment", "42")
        self.assertEqual(selected["selection_order"], "tool_read")
        self.assertEqual(selected["thread"]["tid"], "123")
        self.assertEqual(selected["read_focus"], "续航")
        self.assertEqual(len(selected["material"]["comments"]), 5)  # 6 层去掉 1 楼

    async def test_already_commented_thread_falls_back_to_code_read(self):
        self.engine.history.append({"kind": "comment", "platform": "tieba",
                                    "url": "https://tieba.baidu.com/p/123"})
        selected = await self.actions.prepare(self.session, "comment", "42")
        # 工具选中了已评论的帖子 → 不采用，回落代码读帖（同样没有可用的帖）
        self.assertIn("skip", selected)

    async def test_tool_read_off_skips_agent_entirely(self):
        self.settings.update({"tieba_tool_read": False})
        await self.actions.prepare(self.session, "comment", "42")
        self.assertEqual(self.provider.calls, [])


if __name__ == "__main__":
    unittest.main()
