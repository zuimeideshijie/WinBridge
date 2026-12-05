"""Unit tests for the flatpak sandbox runtime plumbing.

These cover the parts that decide *how* a sandboxed bottle invokes Wine —
path rewriting, mount points, environment — plus the container-side switch.
Nothing here needs flatpak, Wine or a real prefix.
"""

import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from winbridge.core import sandbox
from winbridge.core.bottle import Bottle
from winbridge.core.sandbox import SandboxRuntime


class WineRootTests(unittest.TestCase):
    def test_resolves_symlinked_wine_into_its_own_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wine-stable"
            (root / "bin").mkdir(parents=True)
            (root / "lib").mkdir()
            real = root / "bin" / "wine"
            real.write_text("")
            link = Path(tmp) / "usr-bin-wine"
            link.symlink_to(real)

            self.assertEqual(sandbox.wine_root(str(link)), root)

    def test_rejects_system_wine(self):
        # A distro Wine lives in /usr; bind-mounting /usr would replace the
        # sandbox runtime's libc, so it must be refused.
        with mock.patch.object(sandbox.os.path, "realpath",
                               return_value="/usr/bin/wine"):
            self.assertIsNone(sandbox.wine_root("/usr/bin/wine"))


class SandboxCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # A fake GL extension deployment: lib/dri plus a Vulkan ICD.
        self.ext = Path(self.tmp.name) / "GL.default/files"
        (self.ext / "lib" / "dri").mkdir(parents=True)
        (self.ext / "lib" / "vulkan" / "icd.d").mkdir(parents=True)
        (self.ext / "lib" / "vulkan" / "icd.d" / "intel_icd.json").write_text("{}")
        self.patches = [
            mock.patch.object(sandbox, "extension_files",
                              lambda ext_id: [self.ext] if "GL" in ext_id else []),
            mock.patch.object(sandbox, "wine_root",
                              return_value=Path("/opt/wine-stable")),
        ]
        for p in self.patches:
            p.start()
        self.runtime = SandboxRuntime()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_mounts_home_wine_and_graphics_extensions(self):
        with mock.patch.object(sandbox.os.path, "realpath",
                               return_value="/opt/wine-stable/bin/wine"):
            cmd = self.runtime.command(["/usr/bin/wine", "run.exe"],
                                       "/usr/bin/wine", {"WINEPREFIX": "/p"})
        self.assertEqual(cmd[:2], ["flatpak", "run"])
        self.assertIn("--filesystem=home", cmd)
        self.assertIn("--filesystem=/opt/wine-stable:ro", cmd)
        self.assertIn(f"--filesystem={self.ext}:ro", cmd)
        self.assertIn("--command=bash", cmd)
        script = cmd[-1]
        self.assertIn("WINEPREFIX=/p", script)
        # The host-only /usr/bin symlink is replaced by its real target.
        self.assertIn("/opt/wine-stable/bin/wine", script)
        self.assertNotIn("/usr/bin/wine run.exe", script)

    def test_mounts_shared_wineserver_dir(self):
        """Every sandbox must see one wineserver dir, or one prefix gets two."""
        cmd = self.runtime.command(["/opt/wine-stable/bin/wine", "run.exe"],
                                   "/opt/wine-stable/bin/wine", {})
        expected = f"--filesystem=/tmp/.wine-{os.getuid()}"
        self.assertIn(expected, cmd)
        self.assertTrue(Path(f"/tmp/.wine-{os.getuid()}").is_dir())
        # Narrow mount: /tmp itself stays private to the sandbox.
        self.assertNotIn("--filesystem=/tmp", cmd)

    def test_graphics_env_points_at_sandbox_mesa(self):
        with mock.patch.object(sandbox.os.path, "realpath",
                               return_value="/opt/wine-stable/bin/wine"):
            cmd = self.runtime.command(["/opt/wine-stable/bin/wine"],
                                       "/opt/wine-stable/bin/wine", {})
        script = cmd[-1]
        self.assertIn(f"LIBGL_DRIVERS_PATH={self.ext}/lib/dri", script)
        self.assertIn(f"VK_DRIVER_FILES=", script)

    def test_shell_command_keeps_wine_command_string(self):
        cmd = self.runtime.shell_command("wine reg query HKLM\\X",
                                         "/opt/wine-stable/bin/wine",
                                         {"WINEPREFIX": "/p"})
        self.assertEqual(cmd[:2], ["flatpak", "run"])
        self.assertIn("WINEPREFIX=/p", cmd[-1])
        self.assertIn("reg query HKLM\\X", cmd[-1])


class PrefixRuntimeLookupTests(unittest.TestCase):
    def _prefix(self, tmp, payload=None):
        prefix = Path(tmp) / "bottle"
        prefix.mkdir()
        if payload is not None:
            (prefix / "bottle.json").write_text(json.dumps(payload))
        return prefix

    def test_reads_flatpak_from_bottle_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = self._prefix(tmp, {"sandbox": "flatpak"})
            with mock.patch.object(sandbox, "app_installed", return_value=True):
                sandbox.forget_prefix_cache(str(prefix))
                self.assertIsNotNone(sandbox.sandbox_for_prefix(str(prefix)))
            sandbox.forget_prefix_cache(str(prefix))

    def test_host_mode_and_missing_app_mean_no_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = self._prefix(tmp, {"sandbox": "host"})
            self.assertIsNone(sandbox.sandbox_for_prefix(str(host)))

            legacy = Path(tmp) / "legacy"
            legacy.mkdir()
            (legacy / "bottle.json").write_text("{}")
            self.assertIsNone(sandbox.sandbox_for_prefix(str(legacy)))

            wanted = Path(tmp) / "wanted"
            wanted.mkdir()
            (wanted / "bottle.json").write_text('{"sandbox": "flatpak"}')
            with mock.patch.object(sandbox, "app_installed", return_value=False):
                sandbox.forget_prefix_cache(str(wanted))
                self.assertIsNone(sandbox.sandbox_for_prefix(str(wanted)))


class BottleRunTests(unittest.TestCase):
    def test_workdir_is_the_program_folder(self):
        # Old engines resolve their data files relative to the cwd; launching
        # from WinBridge's own directory makes them fail to initialize.
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "bottle"
            prefix.mkdir()
            (prefix / "user.reg").write_text("WINE REGISTRY Version 2\n")
            exe = Path(tmp) / "Game" / "Bin" / "Player.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("")

            bottle = Bottle(str(prefix))
            captured = {}
            bottle.wine = mock.Mock()
            bottle.wine.run.side_effect = lambda *a, **kw: captured.update(kw)

            self.assertTrue(bottle.run(str(exe)))
            self.assertEqual(captured.get("workdir"), str(exe.parent))


class CreateDialogRadioGroupsTests(unittest.TestCase):
    """Architecture and runtime must stay two independent radio groups.

    Qt auto-exclusives radio buttons that share a parent, so adding the
    runtime pair silently joined the arch pair: picking "flatpak 沙箱"
    unchecked the architecture.
    """

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PyQt5.QtWidgets import QApplication
        except ImportError:  # pragma: no cover - PyQt5 is a hard dependency
            raise unittest.SkipTest("PyQt5 未安装")
        cls.app = QApplication.instance() or QApplication([])

    def test_picking_runtime_keeps_architecture(self):
        from winbridge.ui.dialogs import CreateBottleDialog
        dialog = CreateBottleDialog()
        dialog.runtime_sandbox.setChecked(True)
        self.assertTrue(dialog.arch_64.isChecked())
        self.assertFalse(dialog.arch_32.isChecked())
        self.assertEqual(dialog.get_sandbox(), "flatpak")

    def test_picking_architecture_keeps_runtime(self):
        from winbridge.ui.dialogs import CreateBottleDialog
        dialog = CreateBottleDialog()
        dialog.runtime_sandbox.setChecked(True)
        dialog.arch_32.setChecked(True)
        self.assertFalse(dialog.arch_64.isChecked())
        self.assertTrue(dialog.runtime_sandbox.isChecked())
        self.assertEqual(dialog.get_sandbox(), "flatpak")

    def test_windows_version_labels_are_user_friendly(self):
        from winbridge.core.bottle import windows_version_label
        from winbridge.ui.dialogs import CreateBottleDialog

        self.assertEqual(windows_version_label("win81"), "win8.1")
        self.assertEqual(windows_version_label("win2k"), "win2000")
        self.assertEqual(windows_version_label("win10"), "win10")

        dialog = CreateBottleDialog()
        displayed = [dialog.windows_version_combo.itemText(index)
                     for index in range(dialog.windows_version_combo.count())]
        self.assertIn("win8.1", displayed)
        self.assertIn("win2000", displayed)
        self.assertNotIn("win81", displayed)
        self.assertNotIn("win2k", displayed)
        # The combo still stores the key Wine understands.
        self.assertEqual(dialog.windows_version_combo.currentData(), "win10")
        index = dialog.windows_version_combo.findText("win8.1")
        self.assertEqual(dialog.windows_version_combo.itemData(index), "win81")


class WineManagerDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PyQt5.QtWidgets import QApplication
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("PyQt5 未安装")
        cls.app = QApplication.instance() or QApplication([])

    def test_lists_system_and_downloaded_wine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            system_wine = root / "system" / "bin" / "wine"
            system_wine.parent.mkdir(parents=True)
            system_wine.write_text("")

            runner = root / "runners" / "soda-soda-11.0-10"
            (runner / "bin").mkdir(parents=True)
            (runner / "bin" / "wine").write_text("")
            (runner / "runner.json").write_text(json.dumps({
                "id": "soda", "label": "Soda 11", "version": "soda-11.0-10",
                "wine_path": str(runner / "bin" / "wine"),
            }), encoding="utf-8")

            config = SimpleNamespace(
                wine_path=str(system_wine), wine_arch="win64",
                data_dir=root, cache_dir=root / "cache",
                components_dir=root / "components",
                bottles_dir=root / "bottles",
                default_wine_path="",
                set_default_wine=lambda path: None,
                clear_default_wine=lambda path=None: None,
                get=lambda _key, default=None: default)

            from winbridge.ui.dialogs import WineManagerDialog
            dialog = WineManagerDialog(config)
            names = [dialog.installed_table.item(row, 0).text()
                     for row in range(dialog.installed_table.rowCount())]
            self.assertIn("系统 Wine", names)
            self.assertIn("Soda 11", names)

            self.assertFalse(dialog.btn_delete_wine.isEnabled())
            self.assertFalse(dialog.btn_default_wine.isEnabled())
            dialog.installed_table.selectRow(0)
            self.assertTrue(dialog.btn_delete_wine.isEnabled())

    def test_marks_the_default_and_can_change_it(self):
        """新建容器要自动选中默认 Wine，界面上要看得出谁是默认。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            system_wine = root / "system" / "bin" / "wine"
            system_wine.parent.mkdir(parents=True)
            system_wine.write_text("")

            first = root / "runners" / "soda-soda-11.0-9"
            (first / "bin").mkdir(parents=True)
            (first / "bin" / "wine").write_text("")
            (first / "runner.json").write_text(json.dumps({
                "id": "soda", "label": "Soda 11", "version": "soda-11.0-9",
                "wine_path": str(first / "bin" / "wine"),
            }), encoding="utf-8")
            os.utime(first, (1000, 1000))

            second = root / "runners" / "proton11-GE-Proton11-12"
            (second / "bin").mkdir(parents=True)
            (second / "bin" / "wine").write_text("")
            (second / "runner.json").write_text(json.dumps({
                "id": "proton11", "label": "Proton 11",
                "version": "GE-Proton11-12",
                "wine_path": str(second / "bin" / "wine"),
            }), encoding="utf-8")
            os.utime(second, (2000, 2000))

            config = SimpleNamespace(
                wine_path=str(system_wine), wine_arch="win64",
                data_dir=root, cache_dir=root / "cache",
                components_dir=root / "components",
                bottles_dir=root / "bottles",
                default_wine_path="",
                set_default_wine=lambda path: setattr(
                    config, "default_wine_path", path or ""),
                clear_default_wine=lambda path=None: None,
                get=lambda _key, default=None: default)

            from winbridge.ui.dialogs import WineManagerDialog
            dialog = WineManagerDialog(config)

            def defaults():
                return [dialog.installed_table.item(row, 2).text()
                        for row in range(dialog.installed_table.rowCount())]

            def names():
                return [dialog.installed_table.item(row, 0).text()
                        for row in range(dialog.installed_table.rowCount())]

            # Rows are the system Wine first, then the runners newest-first;
            # the default is the one installed first, i.e. the oldest runner.
            self.assertEqual(names(), ["系统 Wine", "Proton 11", "Soda 11"])
            self.assertEqual(defaults(), ["", "", "默认"])

            row = names().index("Proton 11")
            dialog.installed_table.selectRow(row)
            self.assertTrue(dialog.btn_default_wine.isEnabled())
            dialog.set_default_selected()

            self.assertEqual(config.default_wine_path,
                             str(second / "bin" / "wine"))
            self.assertEqual(defaults(), ["", "默认", ""])
            # Already the default: nothing left to do.
            dialog.installed_table.selectRow(row)
            self.assertFalse(dialog.btn_default_wine.isEnabled())


class IcdRewriteTests(unittest.TestCase):
    """32-bit Vulkan drivers must be reachable from inside the sandbox.

    A GL extension's own manifest names its driver by the path flatpak would
    deploy it to. WinBridge bind-mounts the extension's `files` directory
    instead, and only the 64-bit extension is deployed by the runtime, so a
    32-bit Wine process found no Vulkan driver at all: every DXVK/VKD3D
    program died with "Failed to create Vulkan instance".
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.files = root / "GL32.default" / "files"
        (self.files / "lib" / "vulkan" / "icd.d").mkdir(parents=True)
        (self.files / "lib" / "libvulkan_intel.so").write_text("")
        self.source = (self.files / "lib" / "vulkan" / "icd.d"
                       / "intel_icd.i686.json")
        self.source.write_text(json.dumps({
            "file_format_version": "1.0.0",
            "ICD": {
                "library_path": ("/usr/lib/i386-linux-gnu/GL/default/lib/"
                                 "libvulkan_intel.so"),
                "api_version": "1.4.321",
            },
        }), encoding="utf-8")
        self.out = root / "icd.d"

    def test_points_the_driver_at_the_mounted_extension(self):
        rewritten = sandbox.rewrite_icd(self.source, self.files, self.out)
        self.assertIsNotNone(rewritten)
        data = json.loads(rewritten.read_text(encoding="utf-8"))
        self.assertEqual(data["ICD"]["library_path"],
                         str(self.files / "lib" / "libvulkan_intel.so"))
        self.assertEqual(data["ICD"]["api_version"], "1.4.321")

    def test_rewriting_twice_reuses_the_same_file(self):
        first = sandbox.rewrite_icd(self.source, self.files, self.out)
        second = sandbox.rewrite_icd(self.source, self.files, self.out)
        self.assertEqual(first, second)
        self.assertEqual(len(list(self.out.glob("*.json"))), 1)

    def test_a_missing_driver_is_not_published(self):
        (self.files / "lib" / "libvulkan_intel.so").unlink()
        self.assertIsNone(sandbox.rewrite_icd(self.source, self.files,
                                              self.out))

    def test_graphics_env_publishes_only_reachable_manifests(self):
        with mock.patch.object(
                sandbox, "extension_files",
                lambda ext_id: [self.files] if "GL32" in ext_id else []), \
             mock.patch.object(sandbox, "ICD_DIR", self.out):
            env = sandbox._graphics_env()
        self.assertEqual(env["VK_DRIVER_FILES"], env["VK_ICD_FILENAMES"])
        self.assertIn(str(self.out), env["VK_DRIVER_FILES"])
        self.assertNotIn("/usr/lib/i386-linux-gnu/GL", env["VK_DRIVER_FILES"])
        self.assertEqual(len(list(self.out.glob("*.json"))), 1)

    def test_stale_manifests_are_pruned(self):
        self.out.mkdir(parents=True)
        (self.out / "old.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(
                sandbox, "extension_files",
                lambda ext_id: [self.files] if "GL32" in ext_id else []), \
             mock.patch.object(sandbox, "ICD_DIR", self.out):
            sandbox._graphics_env()
        self.assertFalse((self.out / "old.json").exists())
        self.assertEqual(len(list(self.out.glob("*.json"))), 1)


class StaleServerDirTests(unittest.TestCase):
    """Leftover wineserver dirs break the next sandboxed launch.

    With a stale `/tmp/.wine-<uid>/server-*` directory around, winecfg came up
    and vanished again after a few seconds (and, with several of them, hung
    with a second wineserver on the same prefix).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _server_dir(self, name: str, age: float = 60.0,
                    socket_file: bool = False) -> Path:
        entry = self.root / name
        entry.mkdir(parents=True)
        (entry / "lock").write_text("")
        if socket_file:
            # A socket file nobody is listening on any more.
            dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            dead.bind(str(entry / "socket"))
            dead.close()
        stamp = time.time() - age
        os.utime(entry, (stamp, stamp))
        return entry

    def test_removes_a_dir_without_a_socket(self):
        stale = self._server_dir("server-805-aaaaaa")
        removed = sandbox.prune_stale_server_dirs(self.root)
        self.assertEqual(removed, ["server-805-aaaaaa"])
        self.assertFalse(stale.exists())

    def test_removes_a_socket_nobody_serves(self):
        stale = self._server_dir("server-805-bbbbbb", socket_file=True)
        self.assertEqual(sandbox.prune_stale_server_dirs(self.root),
                         ["server-805-bbbbbb"])
        self.assertFalse(stale.exists())

    def test_keeps_a_server_that_is_still_listening(self):
        live = self.root / "server-805-cccccc"
        live.mkdir()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(live / "socket"))
        server.listen(1)
        self.addCleanup(server.close)
        (live / "lock").write_text("")

        self.assertEqual(sandbox.prune_stale_server_dirs(self.root,
                                                         min_age=0.0), [])
        self.assertTrue(live.exists())

    def test_keeps_a_server_that_is_still_starting(self):
        young = self._server_dir("server-805-dddddd", age=0.0)
        self.assertEqual(sandbox.prune_stale_server_dirs(self.root), [])
        self.assertTrue(young.exists())

    def test_ignores_unrelated_entries(self):
        other = self.root / "not-a-server"
        other.mkdir()
        sandbox.prune_stale_server_dirs(self.root)
        self.assertTrue(other.exists())


if __name__ == "__main__":
    unittest.main()