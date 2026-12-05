"""Robustness fixes found by reading the component installer end to end.

Each test pins one behaviour that used to fail silently: a cancellation that
turned into "失败：" with no reason, an installer whose children kept writing
into the prefix after the timeout, overrides attributed to the wrong component,
a truncated preset MSI that could never be replaced, and executable downloads
that skipped certificate checks.
"""

import io
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from winbridge.core.download import (COMPONENT_MAP, ComponentManager,
                                     InstallCancelled)


def make_manager(tmp: Path) -> ComponentManager:
    return ComponentManager(SimpleNamespace(
        cache_dir=tmp / "cache", components_dir=tmp / "components"))


class CancellationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)

    def test_winetricks_branch_lets_cancellation_through(self):
        """A cancel must reach install(), not become 失败 with an empty log."""
        cancelled = SimpleNamespace(is_set=lambda: True)
        with self.assertRaises(InstallCancelled):
            self.manager._install_via_winetricks(
                "corefonts", COMPONENT_MAP["corefonts"], "/prefix",
                cancel_event=cancelled)

    def test_install_reports_cancellation_as_such(self):
        bottle = self.root / "bottle"
        (bottle / "drive_c" / "windows" / "system32").mkdir(parents=True)
        (bottle / "user.reg").write_text("#arch=win64\n")
        self.manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: True,
            prefix_32bit_state=lambda _b: "ok")
        self.manager._bottle_arch = lambda _p: "win64"
        with mock.patch.object(self.manager, "_install_via_winetricks",
                               side_effect=InstallCancelled()):
            ok, log, _o, _f = self.manager.install("corefonts", str(bottle))
        self.assertFalse(ok)
        self.assertEqual(log, "已取消")


class OverrideDiffTests(unittest.TestCase):
    def test_only_changed_entries_are_reported(self):
        diff = ComponentManager._override_diff(
            {"dxgi": "native", "d3d9": "native"},
            {"dxgi": "native", "d3d9": "native,builtin", "riched20": "native"})
        self.assertEqual(diff, {"d3d9": "native,builtin",
                                "riched20": "native"})

    def test_nothing_changed_means_nothing_recorded(self):
        same = {"dxgi": "native"}
        self.assertEqual(ComponentManager._override_diff(same, dict(same)), {})


class ProcessGroupTests(unittest.TestCase):
    def test_timeout_kills_the_whole_group(self):
        manager = make_manager(Path(tempfile.mkdtemp()))
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            manager._run_grouped(["sleep", "30"], None, 1)
        self.assertLess(time.monotonic() - started, 15)


class MsiFallbackTests(unittest.TestCase):
    def test_a_truncated_preset_is_replaced_by_a_download(self):
        """The .deb ships msxml3.msi read-only; deleting it cannot work."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        manager = make_manager(root)
        preset = root / "components" / "winetricks" / "msxml3" / "msxml3.msi"
        preset.parent.mkdir(parents=True)
        preset.write_bytes(b"truncated")
        info = {"label": "MSXML3",
                "msi_assets": {"cache_dir": "msxml3", "file": "msxml3.msi",
                               "url": "https://example.invalid/msxml3.msi"}}
        manager._preset_dirs = lambda: [root / "components" / "winetricks"]

        downloaded = []

        def fake_download(_self, url, dest, *args, **kwargs):
            downloaded.append(dest)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"good")
            return True, ""

        integrity = iter([False, True])  # preset bad, cached copy good

        with mock.patch.object(ComponentManager, "_download_and_verify",
                               fake_download), \
             mock.patch.object(ComponentManager, "_cab_integrity_ok",
                               staticmethod(lambda _p: next(integrity))), \
             mock.patch("subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0, "", "")):
            manager._install_msi_assets(info, str(root / "prefix"))

        self.assertEqual(downloaded,
                         [str(root / "cache" / "winetricks" / "msxml3"
                              / "msxml3.msi")])


class ExtractSafetyTests(unittest.TestCase):
    def test_path_traversal_is_refused(self):
        root = Path(tempfile.mkdtemp())
        archive = root / "evil.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            payload = b"pwned"
            member = tarfile.TarInfo("../escaped.txt")
            member.size = len(payload)
            tf.addfile(member, io.BytesIO(payload))

        manager = make_manager(root)
        dest = root / "out"
        dest.mkdir()
        ok, _message = manager._extract_archive(archive, str(dest))
        self.assertFalse(ok)
        self.assertFalse((root / "escaped.txt").exists())


class TlsTests(unittest.TestCase):
    def test_verified_context_is_tried_first(self):
        calls = []

        def fake_urlopen(request, timeout=None, context=None):
            calls.append(context)
            return "response"

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            from winbridge.core import download
            self.assertEqual(
                download._open_url("https://example.com/x", 5), "response")
        self.assertEqual(calls, [None])

    def test_executable_download_keeps_working_on_a_broken_chain(self):
        import ssl

        calls = []

        def fake_urlopen(request, timeout=None, context=None):
            calls.append(context)
            if len(calls) == 1:
                raise ssl.SSLError("certificate verify failed")
            return "response"

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            from winbridge.core import download
            self.assertEqual(
                download._open_url("https://aka.ms/vc14/vc_redist.x86.exe", 5),
                "response")
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(calls[1])  # unverified fallback context

    def test_broken_chain_on_a_third_party_host_still_fails(self):
        import ssl

        def fake_urlopen(request, timeout=None, context=None):
            raise ssl.SSLError("certificate verify failed")

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            from winbridge.core import download
            with self.assertRaises(ssl.SSLError):
                download._open_url("https://mirror.example.com/x", 5)


class GatingTests(unittest.TestCase):
    """Only components that run 32-bit code may be blocked by the 32-bit check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)
        self.manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: False)
        self.manager._bottle_arch = lambda _p: "win64"

    def test_directx_redist_is_only_unpacked_so_it_is_not_blocked(self):
        with mock.patch.object(self.manager, "_install_directx_redist",
                               return_value=(True, "", {}, [])) as run:
            ok, _log, _o, _f = self.manager.install("d3dx9", "/prefix")
        self.assertTrue(ok)
        run.assert_called_once()

    def test_an_installer_component_is_still_blocked(self):
        ok, log, _o, _f = self.manager.install("dotnet48", "/prefix")
        self.assertFalse(ok)
        self.assertIn("wine32:i386", log)


class InstallNeverEscapesTests(unittest.TestCase):
    """A branch failure must come back as a value, not as an exception."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)
        self.bottle = self.root / "bottle"
        (self.bottle / "drive_c" / "windows" / "system32").mkdir(parents=True)
        (self.bottle / "user.reg").write_text("#arch=win64\n")
        self.manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: True,
            prefix_32bit_state=lambda _b: "ok")
        self.manager._bottle_arch = lambda _p: "win64"

    def test_an_oserror_before_the_branch_try_is_reported(self):
        with mock.patch.object(self.manager, "_install_via_winetricks",
                               side_effect=OSError("No space left on device")):
            ok, log, _o, _f = self.manager.install("corefonts",
                                                   str(self.bottle))
        self.assertFalse(ok)
        self.assertIn("No space left on device", log)


class UninstallPathTests(unittest.TestCase):
    """Records must stay inside drive_c/windows, absolute or not at all."""

    def test_an_absolute_record_cannot_delete_outside_the_prefix(self):
        root = Path(tempfile.mkdtemp())
        manager = make_manager(root)
        prefix = root / "bottle"
        (prefix / "drive_c" / "windows").mkdir(parents=True)
        victim = root / "outside.dll"
        victim.write_text("keep me")

        ok, message = manager.uninstall(
            "dxvk", str(prefix), files=[str(victim)], overrides={})

        self.assertTrue(victim.exists(), message)
        self.assertFalse(ok)  # nothing restored, so it reports the skip
        self.assertIn("跳过可疑记录", message)


class NewerRuntimeTests(unittest.TestCase):
    """1638 means a newer VC++ runtime is installed; do not downgrade it."""

    def test_overlay_is_skipped_on_1638(self):
        root = Path(tempfile.mkdtemp())
        manager = make_manager(root)
        manager._bottle_arch = lambda _p: "win64"
        manager._wine_for_bottle = lambda _p: SimpleNamespace(
            wine_path="/usr/bin/wine", environment=lambda: {},
            run_cmd=lambda *a, **k: None)
        info = {"label": "Visual C++ 2019",
                "redist": {
                    "urls": {"x86": "https://example.invalid/vc.exe"},
                    "success_codes": [0, 3010, 1641, 1638],
                    "overrides": {"msvcp140": "native,builtin"}}}

        def fake_download(_self, url, dest, *args, **kwargs):
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"MZ" + b"0" * (70 * 1024))
            return True, ""

        with mock.patch.object(ComponentManager, "_download_and_verify",
                               fake_download), \
             mock.patch.object(ComponentManager, "_run_grouped",
                               return_value=subprocess.CompletedProcess(
                                   [], 1638, "", "")), \
             mock.patch.object(ComponentManager, "_overlay_redist_dlls",
                               side_effect=AssertionError("must not overlay")), \
             mock.patch.object(ComponentManager, "_set_dll_overrides",
                               return_value=(True, "")):
            ok, message, _o, _f = manager._install_redist_exe(
                "vcrun2019", info, str(root / "prefix"))

        self.assertTrue(ok, message)


class SpeedParseTests(unittest.TestCase):
    def test_real_rate(self):
        self.assertEqual(ComponentManager._parse_speed("1.2 MB/s"),
                         "  1.2 MB/s")

    def test_sizes_and_words_are_not_rates(self):
        for line in ("1.2M objects", "x86", "50%  1.2M  2.0M  1.1M  3"):
            self.assertEqual(ComponentManager._parse_speed(line), "", line)


class PeArchTests(unittest.TestCase):
    def pe(self, machine: int) -> Path:
        path = Path(tempfile.mkdtemp()) / "x.dll"
        header = bytearray(0x40)
        header[:2] = b"MZ"
        header[0x3C:0x40] = (0x40).to_bytes(4, "little")
        body = b"PE\0\0" + machine.to_bytes(2, "little")
        path.write_bytes(bytes(header) + body)
        return path

    def test_only_amd64_is_64bit(self):
        from winbridge.core.download import pe_is_64bit
        self.assertIs(pe_is_64bit(self.pe(0x8664)), True)
        self.assertIs(pe_is_64bit(self.pe(0x014C)), False)

    def test_arm64_is_unknown_not_64bit(self):
        from winbridge.core.download import pe_is_64bit
        self.assertIsNone(pe_is_64bit(self.pe(0xAA64)))


class FontComponentTests(unittest.TestCase):
    """cjkfonts is pure file+registry work and its payloads are predownloaded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)
        self.downloaded = []

        def fake_download(_self, url, dest, *args, **kwargs):
            self.downloaded.append(dest)
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"x" * 100)
            return True, ""

        self.patches = [
            mock.patch.object(ComponentManager, "_download_and_verify",
                              fake_download),
            mock.patch.object(ComponentManager, "_verify_file",
                              staticmethod(lambda p: (Path(p).exists(), ""))),
            mock.patch.object(ComponentManager, "_pinned_ok",
                              lambda _self, _p, _e: True),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_cjkfonts_predownloads_both_payloads(self):
        ok, message = self.manager.prefetch("cjkfonts")
        self.assertTrue(ok, message)
        names = sorted(Path(path).name for path in self.downloaded)
        self.assertEqual(names, ["SourceHanSans.ttc.zip",
                                 "unifont-13.0.06.ttf"])
        # winetricks reads them from this exact layout
        self.assertTrue(any("winetricks/sourcehansans" in path
                            for path in self.downloaded), self.downloaded)
        self.assertTrue(any("winetricks/unifont" in path
                            for path in self.downloaded), self.downloaded)

    def test_font_components_do_need_the_32bit_half(self):
        """winetricks registers fonts via syswow64\\regedit.exe as well."""
        manager = make_manager(self.root)
        manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: False,
            prefix_32bit_state=lambda _b: "no_wine32")
        manager._bottle_arch = lambda _p: "win64"
        with mock.patch.object(manager, "_install_via_winetricks") as run:
            ok, log, _o, _f = manager.install("cjkfonts", "/prefix")
        self.assertFalse(ok)
        self.assertIn("wine32:i386", log)
        run.assert_not_called()

    def test_a_broken_prefix_is_pointed_at_the_repair_button(self):
        """The VM case: wine32 installed, but the prefix was built without it."""
        manager = make_manager(self.root)
        manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: True,
            prefix_32bit_state=lambda _b: "broken_prefix")
        manager._bottle_arch = lambda _p: "win64"
        with mock.patch.object(manager, "_install_via_winetricks") as run:
            ok, log, _o, _f = manager.install("cjkfonts", "/prefix")
        self.assertFalse(ok)
        self.assertIn("修复 32 位半边", log)
        self.assertIn("syswow64", log)
        run.assert_not_called()

    def test_the_direct_font_path_needs_no_32bit_wine(self):
        """allfonts copies files and registers with the 64-bit regedit."""
        manager = make_manager(self.root)
        manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: False,
            prefix_32bit_state=lambda _b: "broken_prefix")
        manager._bottle_arch = lambda _p: "win64"
        with mock.patch.object(manager, "_install_direct",
                               return_value=(True, "", {}, [])) as run:
            ok, _log, _o, _f = manager.install("allfonts", "/prefix")
        self.assertTrue(ok)
        run.assert_called_once()

    def test_installers_are_still_blocked(self):
        manager = make_manager(self.root)
        manager._wine_for_bottle = lambda _p: SimpleNamespace(
            supports_32bit=lambda: False,
            prefix_32bit_state=lambda _b: "no_wine32")
        manager._bottle_arch = lambda _p: "win64"
        ok, log, _o, _f = manager.install("dotnet48", "/prefix")
        self.assertFalse(ok)
        self.assertIn("wine32:i386", log)


class SessionHintTests(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager(Path(tempfile.mkdtemp()))
        self.manager._wine_for_bottle = lambda _p: SimpleNamespace(
            prefix_32bit_state=lambda _b: "ok")

    def test_hint_carries_the_real_prefix_path(self):
        hint = self.manager._session_hint("/tmp/bottles/game")
        self.assertIn("WINEPREFIX=/tmp/bottles/game wineserver -k", hint)
        self.assertNotIn("<", hint)

    def test_an_explicit_timeout_is_not_blamed_on_the_session(self):
        log = ("安装超时（300 秒没有任何输出，已终止）\n"
               "wine client error:0: recvmsg: Connection reset by peer")
        ok, out, _o, _f = self.manager._explain_result(
            "/prefix", (False, log, {}, []))
        self.assertFalse(ok)
        self.assertEqual(out, log)   # untouched, no misleading hint

    def test_font_files_are_discovered(self):
        prefix = Path(tempfile.mkdtemp()) / "bottle"
        fonts = prefix / "drive_c" / "windows" / "Fonts"
        fonts.mkdir(parents=True)
        (fonts / "sourcehansans.ttc").write_text("x")
        self.assertEqual(ComponentManager._font_names(str(prefix)),
                         {"sourcehansans.ttc"})


class CacheStatusMessageTests(unittest.TestCase):
    """The preset warning must not fire when the cache already has the files."""

    def messages(self, cached: bool) -> list:
        import tempfile as _tempfile
        from winbridge.core.wine import Wine

        root = Path(_tempfile.mkdtemp())
        wt = root / "cache" / "winetricks"
        for entry in COMPONENT_MAP["cjkfonts"]["winetricks_files"]:
            path = wt / entry["cache_dir"] / entry["file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            if cached:
                path.write_bytes(b"x" * 10)
        manager = ComponentManager(SimpleNamespace(
            data_dir=root / "data", cache_dir=root / "cache",
            components_dir=root / "components", wine_path="/usr/bin/wine"))
        manager._preset_dirs = lambda: []
        manager._wine_for_bottle = lambda _p: Wine("/usr/bin/wine")
        manager._suspend_app_overrides = lambda _p: {}
        manager._restore_dll_overrides = lambda *a: None
        manager._predownload_winetricks_files = lambda *a, **k: None
        seen = []
        with mock.patch("subprocess.Popen", side_effect=OSError("stop")):
            manager._install_via_winetricks(
                "cjkfonts", COMPONENT_MAP["cjkfonts"], str(root / "prefix"),
                lambda v, t, m=None: seen.append(m or ""))
        return [line for line in seen if "缓存" in line or "联网" in line]

    def test_no_network_warning_when_the_cache_is_complete(self):
        self.assertEqual(self.messages(True),
                         ["组件文件已在缓存，无需联网下载"])

    def test_missing_files_are_named(self):
        lines = self.messages(False)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("SourceHanSans.ttc.zip", lines[0])
        self.assertIn("unifont-13.0.06.ttf", lines[0])


if __name__ == "__main__":
    unittest.main()