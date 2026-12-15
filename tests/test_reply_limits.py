"""回复相关：接口回查、每楼同人次数上限、@ 回复。"""
from __future__ import annotations

import copy
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from core.manual_actions import ManualActions
from core.settings import SettingsStore
from core.tieba_actions import TiebaSession


def make_thread(tid="123", author_id="99", floors=3):
    posts = [{"pid": "100", "floor": "1", "author_id": author_id, "author": "楼主", "content": "正文"}]
    for index in range(2, floors + 1):
        posts.append({"pid": str(100 + index), "floor": str(index), "author_id": "55",
                      "author": f"吧友{index}", "content": f"第{index}楼"})
    return {"tid": tid, "fid": "77", "forum": "大肥鱼", "title": "标题", "body": "正文",
            "author_id": author_id, "url": f"https://tieba.baidu.com/p/{tid}", "posts": posts}


class VerifyReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = TiebaSession(None, "default")
        self.thread = make_thread()

    async def test_matches_sub_comment_by_uid_and_content(self):
        self.session.floor_comments = AsyncMock(return_value=[
            {"pid": "900", "author_id": "42", "content": "举报者也挺无奈的喵"},
            {"pid": "901", "author_id": "55", "content": "别人说的话"},
        ])
        pid = await self.session.verify_reply(self.thread, "举报者也挺无奈的喵", "42",
                                              target={"parent_pid": "100"})
        self.assertEqual(pid, "900")

    async def test_matches_by_pid_hint(self):
        self.session.floor_comments = AsyncMock(return_value=[{"pid": "902", "author_id": "42", "content": "x"}])
        pid = await self.session.verify_reply(self.thread, "完全不同的正文", "42",
                                              target={"parent_pid": "100"}, pid_hint="902")
        self.assertEqual(pid, "902")

    async def test_falls_back_to_floors_for_plain_comment(self):
        self.session.thread = AsyncMock(return_value={"posts": [
            {"pid": "800", "author_id": "42", "content": "长焦够用喵"}]})
        pid = await self.session.verify_reply(self.thread, "长焦够用喵", "42")
        self.assertEqual(pid, "800")

    async def test_ignores_other_people(self):
        self.session.floor_comments = AsyncMock(return_value=[
            {"pid": "900", "author_id": "55", "content": "长焦够用喵"}])
        self.session.thread = AsyncMock(return_value={"posts": []})
        pid = await self.session.verify_reply(self.thread, "长焦够用喵", "42",
                                              target={"parent_pid": "100"})
        self.assertEqual(pid, "")

    async def test_returns_empty_when_nothing_found(self):
        self.session.floor_comments = AsyncMock(return_value=[])
        self.session.thread = AsyncMock(return_value={"posts": []})
        self.assertEqual(await self.session.verify_reply(self.thread, "正文", "42"), "")


class FloorLimitTests(unittest.IsolatedAsyncioTestCase):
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
        self.engine = types.SimpleNamespace(
            settings=self.settings,
            accounts=types.SimpleNamespace(active_account=lambda platform: self.account),
            browser=types.SimpleNamespace(
                takeovers=types.SimpleNamespace(has_account=Mock(return_value=False)),
                storage_path=lambda *args: self.storage,
                submit_tieba=AsyncMock(return_value={"ok": True, "id": "200", "verified": True, "message": ""}),
            ),
            llm=None, writer=types.SimpleNamespace(draft=AsyncMock()), _busy=False,
            history=[], save=Mock(), stats=lambda: self.stats,
        )
        self.actions = ManualActions(self.engine, self.root)

    def add_job(self, parent_pid="100", author_id="55", tid="123", ok=True, uid="42"):
        self.actions.jobs[f"job{len(self.actions.jobs)}"] = {
            "kind": "reply", "ok": ok, "uid": uid,
            "thread": {"tid": tid}, "target": {"parent_pid": parent_pid, "author_id": author_id},
        }

    def test_counts_only_successful_replies_on_same_floor_and_author(self):
        self.add_job()
        self.add_job()
        self.add_job(parent_pid="101")          # 不同楼，分开算
        self.add_job(author_id="66")            # 同楼不同人，分开算
        self.add_job(tid="999")                 # 不同帖
        self.add_job(ok=False)                  # 失败不算
        self.assertEqual(self.actions.floor_reply_count("42", "123", "100", "55"), 2)

    def test_limit_blocks_after_two(self):
        target = {"parent_pid": "100", "author_id": "55", "author": "吧友2"}
        self.assertTrue(self.actions.floor_reply_allowed("42", "123", target)[0])
        self.add_job()
        self.assertTrue(self.actions.floor_reply_allowed("42", "123", target)[0])
        self.add_job()
        allowed, why = self.actions.floor_reply_allowed("42", "123", target)
        self.assertFalse(allowed)
        self.assertIn("上限", why)

    def test_limit_is_configurable(self):
        self.settings.update({"reply_per_floor_limit": 1})
        self.add_job()
        self.assertFalse(self.actions.floor_reply_allowed(
            "42", "123", {"parent_pid": "100", "author_id": "55", "author": "吧友2"})[0])

    async def test_prepare_skips_floor_that_reached_limit(self):
        for _ in range(2):
            self.add_job()
        session = types.SimpleNamespace(
            identity=AsyncMock(return_value="42"),
            thread=AsyncMock(return_value=copy.deepcopy(make_thread())),
            latest_threads=AsyncMock(return_value=[]),
            inbox=AsyncMock(return_value=[{
                "tid": "123", "pid": "103", "forum": "大肥鱼", "created_at": time.time(),
                "author_id": "55", "author": "吧友2", "portrait": "tb.fixture",
                "content": "再来一句", "quote_content": "", "quote_pid": "100",
                "quote_user_id": "42", "thread_author_id": "99", "is_floor": True}]),
            submit=AsyncMock(), floor_comments=AsyncMock(return_value=[]),
        )
        result = await self.actions.prepare(session, "reply", "42")
        self.assertIn("skip", result)
        self.assertTrue(any("上限" in reason for reason in result.get("skipped_reasons", [])))


class MentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_mention_is_prepended_for_floor_reply(self):
        from core.browser import BrowserManager
        import test_submission_state as fixtures

        manager = fixtures.SubmissionStateTests()
        manager.setUp()
        manager.manager.settings = types.SimpleNamespace(bool=lambda key: key == "reply_mention",
                                                        int=lambda key: 3)
        self.addAsyncCleanup(manager.asyncTearDown)
        try:
            manager.manager._tieba_open_reply_target = AsyncMock(return_value=manager.editor)
            manager.button.click.side_effect = lambda **kw: manager.hooks["response"](
                fixtures.response(body='{"error_code":0,"data":{"pid":"200"}}'))
            manager.records = [{"id": "200", "text": "@吧友2 是啊。", "author_id": "42"}]
            await manager.manager.submit_tieba(
                "default", manager.page.url, "是啊。", target={"parent_pid": "100", "author": "吧友2"},
                allowed_forums=["大肥鱼"])
            typed = manager.manager._fill_tieba_editor.await_args.args[2]
            self.assertEqual(typed, "@吧友2 是啊。")
        finally:
            await manager.asyncTearDown()


if __name__ == "__main__":
    unittest.main()


class MentionFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = TiebaSession(None, "default")

    def _payload(self, rows=None):
        import json as _json
        if rows is None:
            rows = [{"thread_id": 123, "post_id": 103, "time": 100, "fname": "大肥鱼",
                     "content": "@喵喵 你看这个", "type": 2, "quote_pid": 0,
                     "replyer": {"id": 55, "name": "吧友2", "name_show": "吧友2",
                                 "portrait": "tb.1.x?t=1"},
                     "quote_user": {"id": 0}, "thread_author_user": {"id": 77}}]
        return _json.dumps({"error_code": 0, "error_msg": "", "at_list": rows,
                            "page": {"current_page": 1, "has_more": 0, "has_prev": 0}}).encode()

    async def test_mentions_parse_atme_json(self):
        self.session._request = AsyncMock(return_value=self._payload())
        rows = await self.session.mentions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "@喵喵 你看这个")
        self.assertEqual(rows[0]["author_id"], "55")
        self.assertEqual(rows[0]["tid"], "123")
        self.assertFalse(rows[0]["is_floor"])
        # 请求必须是签名表单打 atme，不是 protobuf
        url = self.session._request.await_args.args[0]
        form = self.session._request.await_args.kwargs["form"]
        self.assertTrue(url.endswith("/c/u/feed/atme"))
        self.assertEqual(form["_client_type"], "20")
        self.assertIn("sign", form)

    async def test_mentions_floor_type(self):
        rows = [{"thread_id": 123, "post_id": 104, "time": 100, "fname": "大肥鱼",
                 "content": "@喵喵 楼中楼", "type": 3, "quote_pid": 102,
                 "replyer": {"id": 55, "name": "吧友2", "name_show": "", "portrait": "p"},
                 "quote_user": {"id": 99}, "thread_author_user": {"id": 77}}]
        self.session._request = AsyncMock(return_value=self._payload(rows))
        got = await self.session.mentions()
        self.assertTrue(got[0]["is_floor"])
        self.assertEqual(got[0]["quote_pid"], "102")
        self.assertEqual(got[0]["quote_user_id"], "99")

    async def test_mentions_empty_list(self):
        self.session._request = AsyncMock(return_value=self._payload([]))
        self.assertEqual(await self.session.mentions(), [])

    async def test_mentions_bad_json_raises(self):
        from core.tieba_actions import TiebaActionError
        self.session._request = AsyncMock(return_value=b"not json")
        with self.assertRaises(TiebaActionError):
            await self.session.mentions()

    def test_check_error_110000_is_login_invalid(self):
        from core.tieba_actions import TiebaActionError, check_error
        with self.assertRaisesRegex(TiebaActionError, "登录状态无效"):
            check_error(110000, "")


class MentionPrepareTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = SettingsStore({"writer_enabled": True, "platforms": ["tieba"],
                                       "tieba_forums": ["大肥鱼"]}, self.root)
        self.storage = self.root / "fixture.storage.json"
        self.storage.write_text("x", encoding="utf-8")
        self.engine = types.SimpleNamespace(
            settings=self.settings,
            accounts=types.SimpleNamespace(active_account=lambda p: types.SimpleNamespace(
                name="default", status="logged_in")),
            browser=types.SimpleNamespace(
                takeovers=types.SimpleNamespace(has_account=Mock(return_value=False)),
                storage_path=lambda *a: self.storage, submit_tieba=AsyncMock()),
            llm=None, writer=types.SimpleNamespace(draft=AsyncMock()), _busy=False,
            history=[], save=Mock(),
            stats=lambda: types.SimpleNamespace(seen_posts=[], comments=0, replies=0),
        )
        self.actions = ManualActions(self.engine, self.root)
        self.mention = {"tid": "123", "pid": "103", "forum": "大肥鱼", "created_at": time.time(),
                        "author_id": "55", "author": "吧友2", "portrait": "tb.fixture",
                        "content": "@喵喵 你看这个", "is_floor": False, "quote_content": "",
                        "quote_pid": "", "quote_user_id": "", "thread_author_id": "99"}
        self.session = types.SimpleNamespace(
            identity=AsyncMock(return_value="42"),
            thread=AsyncMock(return_value=copy.deepcopy(make_thread())),
            latest_threads=AsyncMock(return_value=[]),
            inbox=AsyncMock(return_value=[]),
            mentions=AsyncMock(return_value=[dict(self.mention)]),
            submit=AsyncMock(), floor_comments=AsyncMock(return_value=[]),
        )

    async def test_mention_becomes_a_reply_target(self):
        selected = await self.actions.prepare(self.session, "reply", "42")
        self.assertNotIn("skip", selected)
        self.assertTrue(selected["incoming"]["from_mention"])
        self.assertEqual(selected["target"]["parent_pid"], "103")
        self.assertEqual(selected["target"]["author"], "吧友2")
        self.assertEqual(selected["material"]["post_author"], "楼主")
        self.assertEqual(selected["material"]["incoming_author"], "吧友3")
        self.assertEqual(selected["material"]["incoming_location"], "3 楼")
        self.assertTrue(selected["material"]["incoming"])

    async def test_mentions_can_be_switched_off(self):
        self.settings.update({"reply_mentions": False})
        result = await self.actions.prepare(self.session, "reply", "42")
        self.session.mentions.assert_not_awaited()
        self.assertIn("skip", result)

    async def test_mention_read_failure_does_not_break_replies(self):
        self.session.mentions.side_effect = RuntimeError("boom")
        result = await self.actions.prepare(self.session, "reply", "42")
        self.assertIn("skip", result)   # inbox 也是空的，所以本轮没有目标
