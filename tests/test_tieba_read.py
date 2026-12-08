"""读帖流程（挑帖 → 整页读楼 → 读完判断）的回归测试。"""
from __future__ import annotations

import copy
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from core.manual_actions import ManualActions, floor_material, reply_range, water_title
from core.settings import SettingsStore


def make_thread(tid="123", title="今天又加班", body="加班到现在，真累", floors=6, author_id="99"):
    posts = [{"pid": "100", "floor": "1", "author_id": author_id, "author": "楼主", "content": body}]
    for index in range(2, floors + 1):
        posts.append({"pid": str(100 + index), "floor": str(index), "author_id": str(40 + index),
                      "author": f"吧友{index}", "content": f"第{index}楼说的话"})
    return {"tid": tid, "fid": "77", "forum": "大肥鱼", "title": title, "body": body,
            "author_id": author_id, "url": f"https://tieba.baidu.com/p/{tid}", "posts": posts}


class PureFunctionTests(unittest.TestCase):
    def test_water_titles(self):
        for title in ("顶", "cy", "插眼", "哈", "签到", "+3", " 顶 "):
            self.assertTrue(water_title(title), title)
        for title in ("手机拍月亮教程", "求推荐 3000 以内的手机", "cy 这个怎么弄"):
            self.assertFalse(water_title(title), title)

    def test_reply_range(self):
        self.assertEqual(reply_range("5-200"), (5, 200))
        self.assertEqual(reply_range("200-5"), (5, 200))
        self.assertEqual(reply_range("乱写"), (5, 200))
        self.assertEqual(reply_range(""), (5, 200))

    def test_floor_material_skips_first_floor_and_numbers_floors(self):
        rows = floor_material(make_thread(floors=6))
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["floor"], "2")
        self.assertNotIn("1", [row["floor"] for row in rows])

    def test_floor_material_respects_budget(self):
        thread = make_thread(floors=6)
        for row in thread["posts"][1:]:
            row["content"] = "字" * 500
        rows = floor_material(thread, budget=1200)
        self.assertLessEqual(sum(len(row["content"]) for row in rows), 1200)
        self.assertGreaterEqual(len(rows), 2)


class PrepareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = SettingsStore({"writer_enabled": True, "platforms": ["tieba"],
                                       "tieba_forums": ["大肥鱼"]}, self.root)
        self.account = types.SimpleNamespace(name="default", status="logged_in")
        self.storage = self.root / "fixture.storage.json"
        self.storage.write_text("fixture-session", encoding="utf-8")
        self.stats = types.SimpleNamespace(seen_posts=[], comments=0, replies=0,
                                           next_comment_at="future", next_reply_at="future")
        self.llm = types.SimpleNamespace(available=True, complete=AsyncMock(return_value="值得：是\n话题：加班\n理由：能接一句"))
        self.writer = types.SimpleNamespace(draft=AsyncMock())
        self.engine = types.SimpleNamespace(
            settings=self.settings,
            accounts=types.SimpleNamespace(active_account=lambda platform: self.account),
            browser=types.SimpleNamespace(
                takeovers=types.SimpleNamespace(has_account=Mock(return_value=False)),
                storage_path=lambda *args: self.storage,
                submit_tieba=AsyncMock(return_value={"ok": True, "id": "200", "verified": True, "message": ""}),
            ),
            llm=self.llm, writer=self.writer, _busy=False, history=[], save=Mock(), stats=lambda: self.stats,
        )
        self.actions = ManualActions(self.engine, self.root)
        self.session = types.SimpleNamespace(
            identity=AsyncMock(return_value="42"),
            thread=AsyncMock(return_value=copy.deepcopy(make_thread())),
            latest_threads=AsyncMock(return_value=[{"tid": "123", "created_at": 100, "forum": "大肥鱼",
                                                    "title": "今天又加班", "reply_num": 20}]),
            inbox=AsyncMock(return_value=[]), submit=AsyncMock(return_value="200"),
        )

    async def test_water_titles_are_never_read(self):
        self.session.latest_threads.return_value = [
            {"tid": "1", "created_at": 300, "forum": "大肥鱼", "title": "cy", "reply_num": 9},
            {"tid": "123", "created_at": 100, "forum": "大肥鱼", "title": "今天又加班", "reply_num": 20},
        ]
        selected = await self.actions.prepare(self.session, "comment", "42")
        self.assertEqual(selected["thread"]["tid"], "123")
        self.session.thread.assert_awaited_once_with("123")

    async def test_reply_range_candidates_come_first(self):
        self.session.latest_threads.return_value = [
            {"tid": "9", "created_at": 300, "forum": "大肥鱼", "title": "冷帖", "reply_num": 0},
            {"tid": "123", "created_at": 100, "forum": "大肥鱼", "title": "热帖", "reply_num": 30},
        ]
        selected = await self.actions.prepare(self.session, "comment", "42")
        self.assertEqual(selected["thread"]["tid"], "123")
        self.assertEqual(selected["selection_order"], "reply_range_then_created_desc")

    async def test_read_per_round_caps_thread_reads(self):
        self.settings.update({"tieba_read_per_round": 2})
        self.session.latest_threads.return_value = [
            {"tid": str(index), "created_at": 300 - index, "forum": "大肥鱼", "title": f"帖{index}", "reply_num": 20}
            for index in range(1, 6)
        ]
        self.session.thread.return_value = copy.deepcopy(make_thread(tid="999"))
        self.session.thread.return_value.update({"author_id": "42"})  # 自己的帖子 → 全部跳过
        result = await self.actions.prepare(self.session, "comment", "42")
        self.assertIn("skip", result)
        self.assertEqual(self.session.thread.await_count, 2)

    async def test_judge_can_reject_and_fall_through_to_next_thread(self):
        self.llm.complete.side_effect = ["值得：否\n话题：闲聊\n理由：只有水楼", "值得：是\n话题：加班\n理由：能接"]
        self.session.latest_threads.return_value = [
            {"tid": "1", "created_at": 300, "forum": "大肥鱼", "title": "水帖", "reply_num": 20},
            {"tid": "123", "created_at": 100, "forum": "大肥鱼", "title": "加班帖", "reply_num": 20},
        ]
        self.session.thread.side_effect = [copy.deepcopy(make_thread(tid="1")), copy.deepcopy(make_thread())]
        selected = await self.actions.prepare(self.session, "comment", "42")
        self.assertEqual(selected["thread"]["tid"], "123")
        self.assertEqual(self.llm.complete.await_count, 2)
        self.assertTrue(any("不值得回" in reason for reason in selected["skipped_reasons"]))

    async def test_judge_off_skips_the_extra_call(self):
        self.settings.update({"tieba_judge_first": False})
        await self.actions.prepare(self.session, "comment", "42")
        self.llm.complete.assert_not_awaited()

    async def test_whole_page_of_floors_goes_into_material(self):
        self.session.thread.return_value = copy.deepcopy(make_thread(floors=8))
        selected = await self.actions.prepare(self.session, "comment", "42")
        comments = selected["material"]["comments"]
        self.assertEqual(len(comments), 7)          # 8 层去掉 1 楼
        self.assertEqual(comments[-1]["floor"], "8")  # 前 5 楼之外的内容也在

    async def test_judge_unavailable_still_writes(self):
        self.engine.llm = None
        selected = await self.actions.prepare(self.session, "comment", "42")
        self.assertEqual(selected["thread"]["tid"], "123")


if __name__ == "__main__":
    unittest.main()
