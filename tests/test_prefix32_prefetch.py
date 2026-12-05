"""Prefix 32-bit half, cache-only component download, and the ask-once prompt.

All three came out of the same virtual machine: a container created before
wine32 was installed boots fine for 64-bit programs yet fails every 32-bit one
with `c0000135`, first run nagged for a container just to fetch files, and a
half-finished component install brought its dialog back on every start.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from winbridge.core.download import ComponentManager
from winbridge.core.wine import Wine


def make_prefix(root: Path, arch: str = "win64", syswow64_files: int = 0) -> str:
    """A prefix directory that looks like Wine created it."""
    prefix = root / "bottle"
    (prefix / "drive_c" / "windows" / "system32").mkdir(parents=True)
    (prefix / "drive_c" / "windows" / "system32" / "ntdll.dll").write_text("x")
    (prefix / "user.reg").write_text(f"#arch={arch}\n", encoding="utf-8")
    if syswow64_files:
        syswow64 = prefix / "drive_c" / "windows" / "syswow64"
        syswow64.mkdir(parents=True)
        (syswow64 / "ntdll.dll").write_text("x")
        for index in range(syswow64_files - 1):
            (syswow64 / f"file{index}.dll").write_text("x")
    return str(prefix)


class Prefix32StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.wine = Wine("/usr/bin/wine")

    def test_missing_prefix(self):
        self.assertEqual(self.wine.prefix_32bit_state(str(self.root / "none")),
                         "missing")

    def test_stub_syswow64_is_broken(self):
        """5 files instead of 1000+: the prefix was built without wine32."""
        prefix = make_prefix(self.root, syswow64_files=5)
        with mock.patch.object(Wine, "supports_32bit", return_value=True):
            self.assertEqual(self.wine.prefix_32bit_state(prefix),
                             "broken_prefix")

    def test_no_syswow64_at_all_is_broken(self):
        prefix = make_prefix(self.root)
        with mock.patch.object(Wine, "supports_32bit", return_value=True):
            self.assertEqual(self.wine.prefix_32bit_state(prefix),
                             "broken_prefix")

    def test_complete_syswow64_is_ok(self):
        prefix = make_prefix(self.root, syswow64_files=300)
        with mock.patch.object(Wine, "supports_32bit", return_value=True):
            self.assertEqual(self.wine.prefix_32bit_state(prefix), "ok")

    def test_wine_without_i386_wins_over_the_prefix_check(self):
        prefix = make_prefix(self.root, syswow64_files=300)
        with mock.patch.object(Wine, "supports_32bit", return_value=False):
            self.assertEqual(self.wine.prefix_32bit_state(prefix), "no_wine32")

    def test_win32_prefix_has_nothing_to_check(self):
        prefix = make_prefix(self.root, arch="win32")
        with mock.patch.object(Wine, "supports_32bit", return_value=False):
            self.assertEqual(self.wine.prefix_32bit_state(prefix), "win32")


def fake_result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class Prefix32RepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.wine = Wine("/usr/bin/wine")
        self.calls = []

    def stub_run_cmd(self, verify=fake_result(0, "ok32\n")):
        """wineboot -u recreates syswow64; the verification returns `verify`."""
        prefix = self.prefix

        def run_cmd(_self, bottle_path, args, timeout=None, **_kwargs):
            self.calls.append(args)
            if "wineboot" in args:
                syswow64 = (Path(bottle_path) / "drive_c" / "windows"
                            / "syswow64")
                syswow64.mkdir(parents=True, exist_ok=True)
                (syswow64 / "ntdll.dll").write_text("x")
                for index in range(299):
                    (syswow64 / f"f{index}.dll").write_text("x")
                return fake_result(0)
            return verify

        return mock.patch.object(Wine, "run_cmd", run_cmd)

    def test_rebuilds_syswow64_and_verifies_with_a_32bit_process(self):
        self.prefix = make_prefix(self.root, syswow64_files=5)
        killed = []
        with mock.patch.object(Wine, "kill",
                               side_effect=lambda _p: killed.append(_p)), \
             self.stub_run_cmd():
            ok, message = self.wine.repair_32bit_prefix(self.prefix)

        self.assertTrue(ok, message)
        self.assertEqual(killed, [self.prefix])
        self.assertIn("wineboot -u", self.calls)
        # proof of 32-bit: the syswow64 cmd.exe, not the 64-bit one
        self.assertIn("syswow64", self.calls[-1])
        self.assertIn("300 个文件", message)

    def test_reports_when_the_32bit_process_still_fails(self):
        self.prefix = make_prefix(self.root, syswow64_files=5)
        failing = fake_result(53, "",
                              'wine: failed to open "C:\\\\windows'
                              '\\\\syswow64\\\\cmd.exe": c0000135')
        with mock.patch.object(Wine, "kill", return_value=None), \
             self.stub_run_cmd(verify=failing):
            ok, message = self.wine.repair_32bit_prefix(self.prefix)

        self.assertFalse(ok)
        self.assertIn("仍然起不来", message)
        self.assertIn("c0000135", message)

    def test_reports_when_wineboot_leaves_no_syswow64(self):
        self.prefix = make_prefix(self.root, syswow64_files=5)

        def run_cmd(_self, bottle_path, args, timeout=None, **_kwargs):
            return fake_result(0)

        with mock.patch.object(Wine, "kill", return_value=None), \
             mock.patch.object(Wine, "run_cmd", run_cmd), \
             mock.patch.object(
                 Wine, "_copy_syswow64_from_fresh_prefix",
                 return_value=(0, "临时前缀也没有 syswow64，"
                                  "请改用自带 32 位的运行时或新建容器")):
            ok, message = self.wine.repair_32bit_prefix(self.prefix)

        self.assertFalse(ok)
        self.assertIn("新建容器", message)

    def test_refuses_without_a_prefix(self):
        ok, message = self.wine.repair_32bit_prefix(str(self.root / "none"))
        self.assertFalse(ok)
        self.assertIn("没有可用的前缀", message)

    def test_cancel_stops_before_touching_anything(self):
        self.prefix = make_prefix(self.root, syswow64_files=5)
        cancelled = SimpleNamespace(is_set=lambda: True)
        with mock.patch.object(Wine, "kill") as kill:
            ok, message = self.wine.repair_32bit_prefix(
                self.prefix, cancel_event=cancelled)
        self.assertFalse(ok)
        self.assertEqual(message, "已取消")
        kill.assert_not_called()
        self.assertTrue(Path(self.prefix).exists())


    def test_missing_syswow64_is_copied_from_a_fresh_prefix(self):
        """wineboot -u will not re-lay syswow64 on an existing prefix."""
        self.prefix = make_prefix(self.root, syswow64_files=5)

        def run_cmd(_self, bottle_path, args, timeout=None, **_kwargs):
            self.calls.append(args)
            if "wineboot" in args:
                return fake_result(0)          # 什么都不铺
            return fake_result(0, "ok32\n")

        def copy(_self, bottle_path, progress_callback=None,
                 cancel_event=None):
            syswow64 = Path(bottle_path) / "drive_c" / "windows" / "syswow64"
            syswow64.mkdir(parents=True, exist_ok=True)
            (syswow64 / "ntdll.dll").write_text("x")
            for index in range(299):
                (syswow64 / f"f{index}.dll").write_text("x")
            return 300, ""

        with mock.patch.object(Wine, "kill", return_value=None), \
             mock.patch.object(Wine, "run_cmd", run_cmd), \
             mock.patch.object(Wine, "_copy_syswow64_from_fresh_prefix",
                               copy):
            ok, message = self.wine.repair_32bit_prefix(self.prefix)

        self.assertTrue(ok, message)
        self.assertIn("300 个文件", message)
        self.assertIn("syswow64", self.calls[-1])

    def test_copy_fills_only_missing_system32_files(self):
        """DXVK / VC++ DLLs already in system32 must not be overwritten."""
        prefix = Path(self.tmp.name) / "copycase"
        windows = prefix / "drive_c" / "windows"
        (windows / "system32").mkdir(parents=True)
        (windows / "syswow64").mkdir()
        (windows / "user.reg").write_text("")
        (prefix / "user.reg").write_text("#arch=win64\n")
        (prefix / "system.reg").write_text("")
        (windows / "system32" / "d3d9.dll").write_text("dxvk-built")

        def fake_run(cmd, env=None, **kwargs):
            fresh = Path(env["WINEPREFIX"])
            syswow64 = fresh / "drive_c" / "windows" / "syswow64"
            system32 = fresh / "drive_c" / "windows" / "system32"
            syswow64.mkdir(parents=True, exist_ok=True)
            system32.mkdir(parents=True, exist_ok=True)
            (syswow64 / "ntdll.dll").write_text("builtin")
            (syswow64 / "kernel32.dll").write_text("builtin")
            (system32 / "ntdll.dll").write_text("builtin")
            (system32 / "d3d9.dll").write_text("builtin")
            return fake_result(0)

        wine = Wine("/usr/bin/wine")
        with mock.patch("subprocess.run", fake_run):
            copied, problem = wine._copy_syswow64_from_fresh_prefix(str(prefix))

        self.assertEqual(problem, "")
        self.assertGreaterEqual(copied, 3)
        self.assertTrue((windows / "syswow64" / "ntdll.dll").is_file())
        self.assertEqual((windows / "system32" / "d3d9.dll").read_text(),
                         "dxvk-built")     # 没被覆盖
        self.assertTrue((windows / "system32" / "ntdll.dll").is_file())


class PrefetchTests(unittest.TestCase):
    """First run may only fetch files; installing needs a chosen bottle."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = ComponentManager(SimpleNamespace(
            cache_dir=self.root / "cache",
            components_dir=self.root / "components"))
        self.downloaded = []

        def fake_download(_self, url, dest, *args, **kwargs):
            self.downloaded.append(dest)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"x" * 100)
            return True, ""

        self.download_patch = mock.patch.object(
            ComponentManager, "_download_and_verify", fake_download)
        self.verify_patch = mock.patch.object(
            ComponentManager, "_verify_file",
            staticmethod(lambda path: (Path(path).stat().st_size > 10, "")))
        # The fake files cannot match a real release hash.
        self.pin_patch = mock.patch.object(
            ComponentManager, "_pinned_ok", lambda _self, _p, _e: True)
        self.download_patch.start()
        self.verify_patch.start()
        self.pin_patch.start()
        self.addCleanup(self.download_patch.stop)
        self.addCleanup(self.verify_patch.stop)
        self.addCleanup(self.pin_patch.stop)

    def test_a_hash_mismatch_is_discarded(self):
        """A mirror serving something else must not leave a usable file."""
        with mock.patch.object(ComponentManager, "_pinned_ok",
                               lambda _self, _p, _e: False):
            ok, message = self.manager.prefetch("dxvk")
        self.assertFalse(ok)
        self.assertIn("校验值", message)
        cache = self.root / "cache" / "dxvk" / "dxvk-2.7.1.tar.gz"
        self.assertFalse(cache.exists())

    def test_base_list_skips_unreachable_components(self):
        names = ComponentManager.base_components()
        self.assertIn("dxvk", names)
        self.assertIn("dotnet48", names)
        self.assertNotIn("directmusic", names)

    def test_downloads_the_archives_the_project_addresses(self):
        ok, message = self.manager.prefetch("dxvk")
        self.assertTrue(ok, message)
        self.assertEqual([Path(path).name for path in self.downloaded],
                         ["dxvk-2.7.1.tar.gz"])

        ok, message = self.manager.prefetch("vcrun2022")
        self.assertTrue(ok, message)
        self.assertEqual(sorted(Path(path).name for path in self.downloaded[1:]),
                         ["vc_redist.x64.exe", "vc_redist.x86.exe"])

    def test_cached_files_are_not_downloaded_twice(self):
        self.manager.prefetch("dxvk")
        count = len(self.downloaded)
        ok, message = self.manager.prefetch("dxvk")
        self.assertTrue(ok)
        self.assertEqual(len(self.downloaded), count)
        self.assertIn("已在缓存", message)

    def test_corrupt_cache_is_replaced(self):
        self.manager.prefetch("dxvk")
        Path(self.downloaded[0]).write_bytes(b"truncated")
        count = len(self.downloaded)
        self.manager.prefetch("dxvk")
        self.assertEqual(len(self.downloaded), count + 1)

    def test_winetricks_payloads_with_known_urls_are_downloaded(self):
        """.NET/host payloads are the slowest part, so "只下载" must cover them."""
        ok, message = self.manager.prefetch("dotnet48")
        self.assertTrue(ok)
        self.assertIn("下载完成", message)
        self.assertEqual(sorted(Path(path).name for path in self.downloaded),
                         ["dotNetFx40_Full_x86_x64.exe",
                          "ndp48-x86-x64-allos-enu.exe"])

    def test_components_winetricks_owns_entirely_are_deferred(self):
        """No URL of our own and no winetricks_files: install-time only."""
        count = len(self.downloaded)
        ok, message = self.manager.prefetch("corefonts")
        self.assertTrue(ok)
        self.assertIn("winetricks", message)
        self.assertEqual(len(self.downloaded), count)

    def test_font_component_needs_no_download(self):
        ok, message = self.manager.prefetch("allfonts")
        self.assertTrue(ok)
        self.assertIn("无需下载", message)

    def test_unknown_component(self):
        ok, message = self.manager.prefetch("nope")
        self.assertFalse(ok)
        self.assertIn("未知组件", message)

    def test_prefetch_never_touches_a_prefix(self):
        def explode(*_args, **_kwargs):
            raise AssertionError("prefetch must not run Wine")

        with mock.patch.object(ComponentManager, "_wine_for_bottle", explode), \
             mock.patch.object(ComponentManager, "_install_via_winetricks",
                               explode):
            for name in ("dxvk", "vcrun2022", "dotnet48", "d3dx9"):
                self.manager.prefetch(name)


class AskOnceTests(unittest.TestCase):
    """Answering the startup prompt must be the last time it appears."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(
            bottles_dir=self.root, data_dir=self.root,
            cache_dir=self.root / "cache", wine_path="/usr/bin/wine",
            wine_arch="win64", default_wine_path="",
            set_default_wine=lambda path: None,
            clear_default_wine=lambda path=None: None,
            get=lambda key, default=None: default)

    def bottle(self):
        from winbridge.core.bottle import Bottle
        prefix = self.root / "game"
        prefix.mkdir(exist_ok=True)
        (prefix / "user.reg").write_text("#arch=win64\n", encoding="utf-8")
        (prefix / "bottle.json").write_text(
            '{"name": "game", "installed_components": []}', encoding="utf-8")
        return Bottle(str(prefix), config=self.config)

    def test_everything_missing_is_asked_once(self):
        from winbridge.ui.main_window import components_to_ask
        bottle = self.bottle()
        asked = components_to_ask(bottle)
        self.assertIn("dotnet48", asked)

        bottle.decline_components(asked)
        self.assertEqual(components_to_ask(bottle), [])
        # 工具 → 检查缺失组件 still asks on purpose
        self.assertEqual(components_to_ask(bottle, force=True), asked)

    def test_declines_survive_a_reload(self):
        from winbridge.core.bottle import Bottle
        from winbridge.ui.main_window import components_to_ask
        bottle = self.bottle()
        bottle.decline_components(["dotnet48"])
        reloaded = Bottle(str(bottle.path), config=self.config)
        self.assertEqual(reloaded.declined_components, ["dotnet48"])
        self.assertNotIn("dotnet48", components_to_ask(reloaded))

    def test_installing_a_component_removes_it_from_the_question(self):
        from winbridge.ui.main_window import components_to_ask
        bottle = self.bottle()
        bottle.decline_components(["dotnet48"])
        bottle.add_component("dotnet48")
        self.assertNotIn("dotnet48", components_to_ask(bottle, force=True))


class SandboxBuildTests(unittest.TestCase):
    def test_script_is_found_next_to_the_tree(self):
        from winbridge.core.sandbox import build_script_path
        path = build_script_path()
        self.assertIsNotNone(path)
        self.assertTrue(path.is_file())

    def test_without_flatpak_nothing_is_run(self):
        from winbridge.core import sandbox
        with mock.patch.object(sandbox, "flatpak_installed",
                               return_value=False):
            ok, message = sandbox.build_runtime()
        self.assertFalse(ok)
        self.assertIn("flatpak", message)


class SessionFailureHintTests(unittest.TestCase):
    """`wine client error … recvmsg` must come with a reason and a next step."""

    RAW = ("wine client error:0: recvmsg: Connection reset by peer\n"
           "处理中  wine: exit status 1")

    def manager(self, state: str):
        manager = ComponentManager(SimpleNamespace(
            cache_dir=Path("/tmp/cache"), components_dir=Path("/tmp/components")))
        manager._wine_for_bottle = lambda _path: SimpleNamespace(
            prefix_32bit_state=lambda _b: state)
        return manager

    def explain(self, state: str, log: str = None):
        return self.manager(state)._explain_result(
            "/prefix", (False, log if log is not None else self.RAW, {}, []))

    def test_broken_prefix_points_at_the_repair_button(self):
        ok, log, _o, _f = self.explain("broken_prefix")
        self.assertFalse(ok)
        self.assertIn("recvmsg", log)
        self.assertIn("会话在安装过程中断开", log)
        self.assertIn("修复 32 位半边", log)
        self.assertIn(self.RAW, log)   # the raw output is kept

    def test_missing_wine32_points_at_the_install_button(self):
        _ok, log, _o, _f = self.explain("no_wine32")
        self.assertIn("补齐 32 位支持", log)

    def test_healthy_prefix_points_at_ending_the_session(self):
        _ok, log, _o, _f = self.explain("ok")
        self.assertIn("结束容器会话", log)

    def test_other_failures_are_left_untouched(self):
        result = (False, "下载失败：连接超时", {}, [])
        self.assertEqual(self.explain("ok", "下载失败：连接超时"), result)

    def test_success_is_never_rewritten(self):
        result = (True, self.RAW, {}, [])
        self.assertEqual(self.manager("broken_prefix")._explain_result(
            "/prefix", result), result)


if __name__ == "__main__":
    unittest.main()
