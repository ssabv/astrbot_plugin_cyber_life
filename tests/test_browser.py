from __future__ import annotations

import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    import astrbot.api
except ImportError:
    sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("browser-test")
    sys.modules["astrbot.api"] = api

from core.browser import BrowserError, BrowserManager


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manager = BrowserManager(
            types.SimpleNamespace(
                bool=lambda key: True,
                str=lambda key: "chromium" if key == "browser_channel" else "",
            ),
            self.root / "astrbot_plugin_cyber_life",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def binary(self, root, revision="1234"):
        path = root / f"chromium-{revision}" / "chrome-linux64/chrome"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"existing-browser")
        path.chmod(0o755)
        return str(path)

    async def test_at_fill_types_and_picks_dropdown_candidate(self):
        page = types.SimpleNamespace(
            keyboard=types.SimpleNamespace(
                press=AsyncMock(), type=AsyncMock()),
            wait_for_timeout=AsyncMock(),
            evaluate=AsyncMock(side_effect=[True, False]),
        )
        editor = types.SimpleNamespace(click=AsyncMock())
        miss = {"picked": False, "ambiguous": 0, "identities": [], "seen": [],
                "dropdown": ["某人 [{\"portrait\": \"tb.1.abc1234\"}] 容器=at-list"]}
        hit = {"picked": True, "ambiguous": 2, "identities": [{"uid": "1"}, {"uid": "2"}], "seen": []}
        # 用户甲：只打 @ 的常用联系人轮就选到；DSH_静心 七轮全没选到
        with patch.object(self.manager, "_tieba_pick_at_candidate",
                          new=AsyncMock(side_effect=[hit] + [miss] * 7)) as pick:
            mentioned = await self.manager._fill_tieba_editor_with_ats(
                page, editor, ["用户甲", "DSH_静心|dsh_user"], "你们怎么看")
        self.assertEqual(mentioned, ["用户甲"])
        typed = [call.args[0] for call in page.keyboard.type.await_args_list]
        # DSH_静心 依次试：只打@、全名、用户名、静心、DSH、去下划线、DS，最后降级纯文本
        for query in ("DSH_静心", "dsh_user", "静心", "DSH", "DSH静心", "DS"):
            self.assertIn(query, typed)
        self.assertIn("@DSH_静心 ", typed)
        self.assertIn("你们怎么看", typed)
        self.assertEqual(pick.await_count, 8)
        spec = pick.await_args_list[1].args[1]
        self.assertEqual(spec["username"], "dsh_user")
        # 常用联系人轮短等，搜索轮多等
        self.assertEqual(pick.await_args_list[0].kwargs["attempts"], 6)
        self.assertEqual(pick.await_args_list[2].kwargs["attempts"], 12)

    def test_at_query_variants(self):
        spec = {"display": "DSH_静心", "username": "", "uid": "",
                "portrait": "tb.1.1cc57249"}
        self.assertEqual(
            BrowserManager._at_query_variants(spec),
            ["", "DSH_静心", "静心", "DSH", "DSH静心", "DS"])
        plain = {"display": "邪恶大肥鱼", "username": "", "uid": "",
                 "portrait": "tb.1.69612544"}
        self.assertEqual(BrowserManager._at_query_variants(plain),
                         ["", "邪恶大肥鱼", "邪恶"])

    async def test_at_fill_miss_logs_query_and_dropdown_and_cleans_up(self):
        # 模拟编辑器文本：type 追加、Backspace 删一字，验证每轮残留清干净
        # （含只打 @ 的空查询轮），最后只剩降级纯文本 + 正文。
        buf: list[str] = []

        async def fake_type(text, delay=0):
            buf.extend(text)

        async def fake_press(key):
            if key == "Backspace" and buf:
                buf.pop()

        page = types.SimpleNamespace(
            keyboard=types.SimpleNamespace(
                press=AsyncMock(side_effect=fake_press),
                type=AsyncMock(side_effect=fake_type)),
            wait_for_timeout=AsyncMock(),
        )
        editor = types.SimpleNamespace(click=AsyncMock())
        miss = {"picked": False, "ambiguous": 0, "identities": [], "seen": [],
                "dropdown": ["路人甲 [{\"avatar\": \"https://x/tb.1.deadbeef.jpg\"}] 容器=at-list"]}
        with patch.object(self.manager, "_tieba_pick_at_candidate",
                          new=AsyncMock(return_value=miss)):
            with self.assertLogs("browser-test", level="INFO") as logs:
                mentioned = await self.manager._fill_tieba_editor_with_ats(
                    page, editor, ["DSH_静心|portrait:tb.1.1cc57249"], "你们怎么看")
        self.assertEqual(mentioned, [])
        self.assertEqual("".join(buf), "@DSH_静心 你们怎么看")
        joined = "\n".join(logs.output)
        self.assertIn("查询词='静心'", joined)
        self.assertIn("路人甲", joined)
        self.assertIn("tb.1.deadbeef", joined)
        self.assertIn("降级为纯文本", joined)

    def test_existing_plugin_cache_survives_playwright_version_change(self):
        cache = self.root / "astrbot_plugin_qzone_tools/browsers"
        expected = self.binary(cache)
        with patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(cache)}), \
             patch("core.browser.Path.home", return_value=self.root / "home"), \
             patch("core.browser.shutil.which", return_value=None):
            paths = self.manager.local_executables()
        self.assertEqual(paths, [expected])

    def test_standard_cache_and_media_cache_are_discovered(self):
        home = self.root / "home"
        first = self.binary(home / ".cache/ms-playwright")
        second = self.binary(self.root / "astrbot_plugin_media_parser/browsers")
        with patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "0"}), \
             patch("core.browser.Path.home", return_value=home), \
             patch("core.browser.shutil.which", return_value=None):
            self.assertEqual(self.manager.local_executables(), [first, second])

    async def test_missing_current_revision_falls_back_to_existing_binary(self):
        browser = types.SimpleNamespace()
        launch = AsyncMock(side_effect=[RuntimeError("current revision missing"),
                                       RuntimeError("headless revision missing"), browser])
        runtime = types.SimpleNamespace(chromium=types.SimpleNamespace(launch=launch), stop=AsyncMock())
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: types.SimpleNamespace(start=AsyncMock(return_value=runtime))
        with patch.dict(sys.modules, {"playwright": types.ModuleType("playwright"),
                                      "playwright.async_api": api}), \
             patch.object(self.manager, "local_executables", return_value=["/cache/old/chrome"]):
            with patch("core.browser.os.path.exists", return_value=False):
                self.assertIs(await self.manager._ensure(), browser)
        self.assertEqual(launch.await_args_list[-1].kwargs["executable_path"], "/cache/old/chrome")
        runtime.stop.assert_not_awaited()

    async def test_all_launch_failures_stop_playwright(self):
        runtime = types.SimpleNamespace(
            chromium=types.SimpleNamespace(launch=AsyncMock(side_effect=RuntimeError("missing"))),
            stop=AsyncMock(),
        )
        api = types.ModuleType("playwright.async_api")
        api.async_playwright = lambda: types.SimpleNamespace(start=AsyncMock(return_value=runtime))
        with patch.dict(sys.modules, {"playwright": types.ModuleType("playwright"),
                                      "playwright.async_api": api}), \
             patch.object(self.manager, "local_executables", return_value=[]):
            with self.assertRaises(BrowserError):
                await self.manager._ensure()
        runtime.stop.assert_awaited_once()
        self.assertIsNone(self.manager._playwright)

    async def test_installer_uses_persistent_cache_and_fixed_command(self):
        process = types.SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"installed", None)))
        with patch("core.browser.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process) as spawn, \
             patch.object(self.manager, "local_executables", return_value=["/persistent/chrome"]):
            self.assertEqual(await self.manager.install_chromium(), ["/persistent/chrome"])
        self.assertEqual(spawn.await_args.args[1:], ("-m", "playwright", "install", "--no-shell", "chromium"))
        self.assertEqual(spawn.await_args.kwargs["env"]["PLAYWRIGHT_BROWSERS_PATH"], str(self.manager.data_dir / "browsers"))

    async def test_installer_cancellation_kills_child(self):
        import asyncio
        from unittest.mock import Mock
        process = types.SimpleNamespace(returncode=None, communicate=AsyncMock(side_effect=asyncio.CancelledError),
                                        kill=Mock(), wait=AsyncMock())
        with patch("core.browser.asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=process):
            with self.assertRaises(asyncio.CancelledError):
                await self.manager.install_chromium()
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    def prepare_old_runtime(self):
        cache = self.manager.data_dir / "browsers"
        selected = self.binary(cache)
        old = cache / "chromium_headless_shell-1234"
        old.mkdir()
        (old / "old-shell").write_bytes(b"old")
        self.manager.settings.str = lambda key: selected if key == "browser_executable" else ""
        return Path(selected), old

    def test_cleanup_preserves_full_browser_and_unrelated_files(self):
        selected, old = self.prepare_old_runtime()
        other = old.parent / "other-cache"
        other.mkdir()
        result = self.manager.remove_old_headless_shell()
        self.assertTrue(result["removed"])
        self.assertEqual(result["bytes_removed"], 3)
        self.assertFalse(old.exists())
        self.assertTrue(selected.is_file())
        self.assertTrue(other.is_dir())
        self.assertFalse(self.manager.remove_old_headless_shell()["removed"])

    def test_cleanup_rejects_active_shell_and_external_browser(self):
        selected, old = self.prepare_old_runtime()
        for invalid in (str(old / "old-shell"), self.binary(self.root / "external")):
            self.manager.settings.str = lambda key: invalid if key == "browser_executable" else ""
            with self.assertRaises(BrowserError):
                self.manager.remove_old_headless_shell()
            self.assertTrue(old.exists())

    def test_cleanup_rejects_symlink_directory(self):
        selected, old = self.prepare_old_runtime()
        with patch("core.browser.Path.is_symlink", return_value=True):
            with self.assertRaises(BrowserError):
                self.manager.remove_old_headless_shell()
        self.assertTrue(old.is_dir())
        self.assertTrue(selected.is_file())


if __name__ == "__main__":
    unittest.main()
