"""Diagnostics for a Wine that cannot run 32-bit code.

Debian/Ubuntu split Wine into `wine64` and `wine32:i386`. With only the
64-bit half, a win64 prefix still boots and 64-bit programs run, but every
32-bit installer aborts inside syswow64 with

    wine: failed to load L"\\\\??\\\\C:\\windows\\syswow64\\ntdll.dll"
    error c0000135

which WinBridge used to surface as a bare "组件安装失败" — the user had no way
to tell that the missing piece was half of Wine itself.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from winbridge.core.download import ComponentManager
from winbridge.core.wine import Wine
from winbridge.core.wine_runtimes import WineRuntimeManager


def make_wine_tree(root: Path, i386: bool) -> str:
    """A minimal Wine tree; `i386` decides whether the 32-bit half ships."""
    wine = root / "bin" / "wine"
    wine.parent.mkdir(parents=True)
    wine.write_text("")
    if i386:
        payload = root / "lib" / "wine" / "i386-windows"
        payload.mkdir(parents=True)
        (payload / "ntdll.dll").write_text("x")
    return str(wine)


class Supports32BitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_tree_with_i386_payload_supports_32bit(self):
        wine = Wine(make_wine_tree(self.root / "wine-1", i386=True))
        self.assertTrue(wine.supports_32bit())

    def test_64bit_only_tree_is_not_rescued_by_the_system_wine32(self):
        """A downloaded runner is judged by its own tree.

        The host here may well have wine32 installed; that says nothing about
        a portable build, which loads its i386 DLLs from its own lib/wine.
        """
        wine = Wine(make_wine_tree(self.root / "wine-2", i386=False))
        self.assertIsNone(wine.i386_payload_dir())
        self.assertFalse(wine.supports_32bit())

    def test_installing_wine32_takes_effect_without_a_restart(self):
        tree = self.root / "wine-3"
        wine = Wine(make_wine_tree(tree, i386=False))
        self.assertFalse(wine.supports_32bit())

        payload = tree / "lib" / "wine" / "i386-windows"
        payload.mkdir(parents=True)
        (payload / "ntdll.dll").write_text("x")
        self.assertTrue(wine.supports_32bit())

    def test_missing_binary_is_not_32bit_capable(self):
        self.assertFalse(Wine(str(self.root / "nope" / "wine"))
                         .supports_32bit())


def make_manager(wine_ok: bool, arch: str = "win64") -> ComponentManager:
    config = SimpleNamespace(cache_dir=Path("/tmp/cache"),
                             components_dir=Path("/tmp/components"))
    manager = ComponentManager(config)
    manager._wine_for_bottle = lambda _path: SimpleNamespace(
        supports_32bit=lambda: wine_ok,
        prefix_32bit_state=lambda _b: "ok" if wine_ok else "no_wine32")
    manager._bottle_arch = lambda _path: arch
    return manager


class ComponentBlockerTests(unittest.TestCase):
    def test_win64_prefix_without_32bit_names_the_missing_package(self):
        log = make_manager(wine_ok=False)._32bit_blocker("/prefix")
        self.assertIn("c0000135", log)
        self.assertIn("wine32:i386", log)

    def test_supported_wine_is_not_blocked(self):
        self.assertEqual(make_manager(wine_ok=True)._32bit_blocker("/prefix"),
                         "")

    def test_win32_prefix_is_not_blocked(self):
        """A win32 prefix never reaches syswow64; the check would be noise."""
        self.assertEqual(
            make_manager(wine_ok=False, arch="win32")._32bit_blocker("/prefix"),
            "")

    def test_installer_components_abort_before_any_download(self):
        manager = make_manager(wine_ok=False)
        with mock.patch.object(
                manager, "_install_via_winetricks",
                side_effect=AssertionError("should not run")):
            ok, log, overrides, files = manager.install("dotnet48", "/prefix")
        self.assertFalse(ok)
        self.assertIn("wine32:i386", log)
        self.assertEqual((overrides, files), ({}, []))

    def test_file_copy_components_are_not_blocked(self):
        """DXVK only places files; blocking it would be wrong."""
        manager = make_manager(wine_ok=False)
        with mock.patch.object(manager, "_install_precompiled_tarball",
                               return_value=(True, "", {}, [])) as run:
            ok, _log, _o, _f = manager.install("dxvk", "/prefix")
        self.assertTrue(ok)
        run.assert_called_once()

    def test_a_raw_c0000135_log_gets_the_reason_prepended(self):
        manager = make_manager(wine_ok=False)
        raw = ('wine: failed to load L"\\\\??\\\\C:\\windows\\syswow64'
               '\\ntdll.dll"\nerror c0000135')
        ok, log, _o, _f = manager._explain_result(
            "/prefix", (False, raw, {}, []))
        self.assertFalse(ok)
        self.assertIn("wine32:i386", log)
        self.assertIn(raw, log)

    def test_other_failures_are_left_untouched(self):
        manager = make_manager(wine_ok=False)
        result = (False, "下载失败：连接超时", {}, [])
        self.assertEqual(manager._explain_result("/prefix", result), result)

    def test_supported_wine_does_not_rewrite_the_log(self):
        manager = make_manager(wine_ok=True)
        raw = "error c0000135"
        _ok, log, _o, _f = manager._explain_result(
            "/prefix", (False, raw, {}, []))
        self.assertEqual(log, raw)


class Wine32PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = WineRuntimeManager(SimpleNamespace(
            data_dir=self.root, cache_dir=self.root / "cache",
            components_dir=self.root / "components",
            bottles_dir=self.root / "bottles",
            wine_path=str(self.root / "system" / "wine"),
            default_wine_path=""))

    def test_nothing_to_do_when_32bit_works(self):
        wine = make_wine_tree(self.root / "wine-ok", i386=True)
        plan = self.manager.wine32_install_plan(wine)
        self.assertFalse(plan["needed"])
        self.assertFalse(plan["available"])
        self.assertEqual(plan["command"], [])

    def test_distro_wine_gets_a_pkexec_command(self):
        wine = make_wine_tree(self.root / "wine-no32", i386=False)
        with mock.patch.object(WineRuntimeManager, "_wine_root",
                               staticmethod(lambda _p: Path("/usr"))), \
             mock.patch.object(WineRuntimeManager, "_has_i386_arch",
                               return_value=False), \
             mock.patch("winbridge.core.wine_runtimes.shutil.which",
                        side_effect=lambda name: "/usr/bin/" + name):
            plan = self.manager.wine32_install_plan(wine)

        self.assertTrue(plan["needed"])
        self.assertTrue(plan["available"])
        self.assertEqual(plan["command"][:3], ["pkexec", "sh", "-c"])
        script = plan["command"][3]
        self.assertIn("dpkg --add-architecture i386", script)
        self.assertIn("wine32:i386", script)

    def test_i386_already_enabled_skips_adding_it_again(self):
        wine = make_wine_tree(self.root / "wine-no32b", i386=False)
        with mock.patch.object(WineRuntimeManager, "_wine_root",
                               staticmethod(lambda _p: Path("/usr"))), \
             mock.patch.object(WineRuntimeManager, "_has_i386_arch",
                               return_value=True), \
             mock.patch("winbridge.core.wine_runtimes.shutil.which",
                        side_effect=lambda name: "/usr/bin/" + name):
            script = self.manager.wine32_install_plan(wine)["command"][3]
        self.assertNotIn("add-architecture", script)

    def test_a_64bit_only_runner_is_replaced_not_supplemented(self):
        """apt's wine32 only fixes the distro Wine, never a portable tree."""
        wine = make_wine_tree(self.root / "runner" / "files", i386=False)
        plan = self.manager.wine32_install_plan(wine)
        self.assertTrue(plan["needed"])
        self.assertFalse(plan["available"])
        self.assertIn("Wine 版本", plan["reason"])
        self.assertEqual(plan["command"], [])

    def test_non_dpkg_systems_get_manual_instructions(self):
        wine = make_wine_tree(self.root / "wine-rpm", i386=False)
        with mock.patch.object(WineRuntimeManager, "_wine_root",
                               staticmethod(lambda _p: Path("/usr"))), \
             mock.patch("winbridge.core.wine_runtimes.shutil.which",
                        return_value=None):
            plan = self.manager.wine32_install_plan(wine)
        self.assertFalse(plan["available"])
        self.assertIn("wine.i686", plan["reason"])


class CreateBottleWarningTests(unittest.TestCase):
    """The gap has to show up before the first component install fails."""

    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(
            wine_path=str(self.root / "system" / "wine"),
            wine_arch="win64", config_dir=self.root / "config",
            bottles_dir=self.root / "bottles", data_dir=self.root,
            cache_dir=self.root / "cache",
            components_dir=self.root / "components",
            default_wine_path="",
            set_default_wine=lambda path: None,
            clear_default_wine=lambda path=None: None,
            get=lambda key, default=None: default)

    def dialog(self, i386: bool):
        from winbridge.ui.dialogs import CreateBottleDialog
        wine = make_wine_tree(self.root / ("with32" if i386 else "no32"),
                              i386=i386)
        self.config.wine_path = wine
        dialog = CreateBottleDialog(self.config)
        dialog._fill_wine_sources(wine)
        return dialog

    def test_64bit_only_wine_is_flagged_in_the_dialog(self):
        dialog = self.dialog(i386=False)
        self.assertIn("wine32:i386", dialog.wine_ver_hint.text())
        dialog.close()

    def test_a_complete_wine_says_nothing_about_32bit(self):
        dialog = self.dialog(i386=True)
        self.assertNotIn("wine32", dialog.wine_ver_hint.text())
        dialog.close()


if __name__ == "__main__":
    unittest.main()
