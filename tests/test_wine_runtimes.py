"""Tests for the one-click Wine runner installer."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from winbridge.core import wine_runtimes
from winbridge.core.bottle import Bottle
from winbridge.core.wine_runtimes import WineRuntimeManager


class FakeConfig:
    """Stands in for ``core.config.Config``: only what the manager touches."""

    def __init__(self, root: Path, wine_path: str = "/usr/bin/wine"):
        self.data_dir = root
        self.cache_dir = root / "cache"
        self.components_dir = root / "components"
        self.bottles_dir = root / "bottles"
        self.wine_path = wine_path
        self.wine_arch = "win64"
        self.default_wine_path = ""

    def set_default_wine(self, path: str):
        self.default_wine_path = path or ""

    def clear_default_wine(self, path: str = None):
        if path is None or self.default_wine_path == path:
            self.default_wine_path = ""


def make_manager(tmp: Path, wine_path: str = "/usr/bin/wine"):
    return WineRuntimeManager(FakeConfig(tmp, wine_path))


class ResolveAssetTests(unittest.TestCase):
    def test_picks_the_matching_asset(self):
        releases = [{
            "tag_name": "11.22",
            "assets": [
                {"name": "wine-11.22-x86.tar.xz", "size": 1,
                 "browser_download_url": "https://example/x86"},
                {"name": "wine-11.22-amd64.tar.xz", "size": 2,
                 "browser_download_url": "https://example/amd64"},
            ],
        }]
        with mock.patch.object(wine_runtimes, "_fetch_releases",
                               return_value=releases):
            asset = wine_runtimes.resolve_asset("wine11")
        self.assertEqual(asset["name"], "wine-11.22-amd64.tar.xz")
        self.assertEqual(asset["url"], "https://example/amd64")

    def test_skips_releases_without_the_expected_asset(self):
        releases = [
            {"tag_name": "12.0", "assets": [
                {"name": "wine-12.0-amd64.tar.xz", "size": 1,
                 "browser_download_url": "https://example/12"}]},
            {"tag_name": "11.9", "assets": [
                {"name": "wine-11.9-amd64.tar.xz", "size": 1,
                 "browser_download_url": "https://example/11"}]},
        ]
        with mock.patch.object(wine_runtimes, "_fetch_releases",
                               return_value=releases):
            asset = wine_runtimes.resolve_asset("wine11")
        self.assertEqual(asset["version"], "11.9")

    def test_offline_falls_back_to_the_pinned_release(self):
        with mock.patch.object(wine_runtimes, "_fetch_releases",
                               return_value=[]):
            asset = wine_runtimes.resolve_asset("wine11")
        self.assertEqual(asset["version"], "11.22")
        self.assertIn("wine-11.22-amd64.tar.xz", asset["url"])

    def test_soda_prefers_stable_over_experimental(self):
        releases = [
            {"tag_name": "soda-11.0-38-experimental", "assets": [
                {"name": "soda-11.0-38-experimental-x86_64.tar.xz",
                 "size": 1, "browser_download_url": "https://example/exp"}]},
            {"tag_name": "soda-11.0-10", "assets": [
                {"name": "soda-11.0-10-x86_64.tar.xz", "size": 1,
                 "browser_download_url": "https://example/stable"}]},
        ]
        with mock.patch.object(wine_runtimes, "_fetch_releases",
                               return_value=releases):
            asset = wine_runtimes.resolve_asset("soda")
        self.assertEqual(asset["version"], "soda-11.0-10")
        self.assertEqual(asset["url"], "https://example/stable")


class VersionKeyTests(unittest.TestCase):
    def test_prefixes_are_ignored(self):
        self.assertEqual(WineRuntimeManager.version_key("soda-11.0-10"),
                         (11, 0, 10))
        self.assertEqual(WineRuntimeManager.version_key("GE-Proton11-12"),
                         (11, 12))
        self.assertEqual(WineRuntimeManager.version_key("wine-11.22"),
                         (11, 22))

    def test_ordering(self):
        self.assertLess(WineRuntimeManager.version_key("soda-11.0-9"),
                        WineRuntimeManager.version_key("soda-11.0-10"))


class CheckUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)

    def add_runner(self, build_id: str, version: str, name: str = None):
        runner = self.root / "runners" / (name or f"{build_id}-{version}")
        (runner / "bin").mkdir(parents=True)
        wine = runner / "bin" / "wine"
        wine.write_text("")
        (runner / "runner.json").write_text(json.dumps({
            "id": build_id, "label": build_id, "version": version,
            "wine_path": str(wine),
        }), encoding="utf-8")

    def test_reports_newer_release(self):
        self.add_runner("soda", "soda-11.0-9")
        with mock.patch.object(wine_runtimes, "resolve_asset",
                               return_value={"version": "soda-11.0-10"}):
            updates = self.manager.check_updates()
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["latest_version"], "soda-11.0-10")

    def test_ignores_same_version_and_unknown_ids(self):
        self.add_runner("soda", "soda-11.0-10")
        self.add_runner("manual", "1.0", name="manual")
        with mock.patch.object(wine_runtimes, "resolve_asset",
                               return_value={"version": "soda-11.0-10"}):
            updates = self.manager.check_updates()
        self.assertEqual(updates, [])


class DeleteRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)

    def make_runner(self):
        runner = self.root / "runners" / "soda-soda-11.0-9"
        (runner / "bin").mkdir(parents=True)
        wine = runner / "bin" / "wine"
        wine.write_text("")
        (runner / "runner.json").write_text(json.dumps({
            "id": "soda", "label": "Soda 11", "version": "soda-11.0-9",
            "wine_path": str(wine),
        }), encoding="utf-8")
        return self.manager.installed()[0]

    def test_deletes_a_managed_runner(self):
        runner = self.make_runner()
        ok, _message = self.manager.delete_runner(runner)
        self.assertTrue(ok)
        self.assertFalse(Path(runner["path"]).exists())

    def test_refuses_a_path_outside_the_runner_directory(self):
        outside = self.root / "somewhere-else"
        outside.mkdir()
        ok, _message = self.manager.delete_runner(
            {"path": str(outside), "wine_path": str(outside / "bin" / "wine")})
        self.assertFalse(ok)
        self.assertTrue(outside.exists())


class SystemWinePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.wine_root = self.root / "wine-stable"
        (self.wine_root / "bin").mkdir(parents=True)
        self.wine = self.wine_root / "bin" / "wine"
        self.wine.write_text("")
        self.config = FakeConfig(self.root, wine_path=str(self.wine))
        self.manager = WineRuntimeManager(self.config)

    def test_portable_tree_plan(self):
        with mock.patch.object(self.manager, "_dpkg_packages",
                               return_value=[]), \
             mock.patch.object(wine_runtimes.shutil, "which",
                               return_value="/usr/bin/pkexec"):
            plan = self.manager.system_wine_removal_plan()
        self.assertTrue(plan["removable"])
        self.assertEqual(plan["root"], str(self.wine_root))
        self.assertIn("pkexec", plan["command"])

    def test_package_managed_plan_uses_apt(self):
        fake_path = self.wine_root / "bin" / "wine"
        with mock.patch.object(self.manager, "_dpkg_packages",
                               return_value=["wine-stable"]), \
             mock.patch.object(wine_runtimes.shutil, "which",
                               return_value="/usr/bin/apt-get"):
            plan = self.manager.system_wine_removal_plan()
        self.assertTrue(plan["removable"])
        self.assertEqual(plan["packages"], ["wine-stable"])
        self.assertEqual(plan["command"][:4],
                         ["pkexec", "apt-get", "remove", "-y"])
        self.assertIn(str(fake_path), plan["path"])


class InstalledTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)

    def test_reads_runner_json(self):
        runner = self.root / "runners" / "wine11-11.22"
        (runner / "bin").mkdir(parents=True)
        wine = runner / "bin" / "wine"
        wine.write_text("")
        (runner / "runner.json").write_text(json.dumps({
            "id": "wine11", "label": "Wine 11", "version": "11.22",
            "wine_path": str(wine),
        }), encoding="utf-8")

        installed = self.manager.installed()
        self.assertEqual(len(installed), 1)
        self.assertEqual(installed[0]["wine_path"], str(wine))

    def test_accepts_a_hand_installed_tree(self):
        runner = self.root / "runners" / "manual"
        (runner / "files" / "bin").mkdir(parents=True)
        (runner / "files" / "bin" / "wine").write_text("")

        installed = self.manager.installed()
        self.assertEqual(len(installed), 1)
        self.assertTrue(installed[0]["wine_path"].endswith("files/bin/wine"))

    def test_ignores_directories_without_wine(self):
        (self.root / "runners" / "broken").mkdir(parents=True)
        self.assertEqual(self.manager.installed(), [])


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_plain_wine_layout(self):
        (self.root / "wine-11.22" / "bin").mkdir(parents=True)
        (self.root / "wine-11.22" / "bin" / "wine").write_text("")
        source, relative = WineRuntimeManager._find_wine_root(
            self.root, "bin/wine")
        self.assertEqual(source, self.root / "wine-11.22")
        self.assertEqual(relative, "bin/wine")

    def test_proton_layout(self):
        (self.root / "GE-Proton" / "files" / "bin").mkdir(parents=True)
        (self.root / "GE-Proton" / "files" / "bin" / "wine").write_text("")
        source, relative = WineRuntimeManager._find_wine_root(
            self.root, "files/bin/wine")
        self.assertEqual(source, self.root / "GE-Proton")
        self.assertEqual(relative, "files/bin/wine")

    def test_flatten_archive_without_top_directory(self):
        extract = self.root / "extract"
        (extract / "bin").mkdir(parents=True)
        (extract / "bin" / "wine").write_text("")
        dest = self.root / "dest"
        WineRuntimeManager._move_tree(extract, dest, flatten=True)
        self.assertTrue((dest / "bin" / "wine").is_file())


class AvailableBuildsTests(unittest.TestCase):
    def test_exposes_the_requested_versions(self):
        ids = [build["id"] for build in wine_runtimes.available_builds()]
        self.assertEqual(ids, ["wine11", "soda", "proton11", "winege"])
        self.assertTrue(all(build["description"] for build in
                            wine_runtimes.available_builds()))


class DefaultWineTests(unittest.TestCase):
    """Which Wine a new bottle starts from."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)

    def add_runner(self, build_id: str, version: str, mtime: int) -> str:
        runner = self.root / "runners" / f"{build_id}-{version}"
        (runner / "bin").mkdir(parents=True)
        wine = runner / "bin" / "wine"
        wine.write_text("")
        (runner / "runner.json").write_text(json.dumps({
            "id": build_id, "label": build_id, "version": version,
            "wine_path": str(wine),
        }), encoding="utf-8")
        # installed() orders by directory mtime: oldest == installed first.
        os.utime(runner, (mtime, mtime))
        return str(wine)

    def test_the_first_installed_runner_is_the_default(self):
        first = self.add_runner("soda", "soda-11.0-9", 1_000)
        self.add_runner("soda", "soda-11.0-10", 2_000)

        default = self.manager.default_wine()
        self.assertEqual(default["wine_path"], first)
        self.assertEqual(default["source"], "first-installed")
        self.assertTrue(self.manager.is_default(first))

    def test_an_explicit_choice_wins(self):
        self.add_runner("soda", "soda-11.0-9", 1_000)
        newer = self.add_runner("proton11", "GE-Proton11-12", 2_000)

        ok, _message = self.manager.set_default(newer)
        self.assertTrue(ok)
        default = self.manager.default_wine()
        self.assertEqual(default["wine_path"], newer)
        self.assertEqual(default["source"], "user")

    def test_a_deleted_default_falls_back_to_the_first_runner(self):
        first = self.add_runner("soda", "soda-11.0-9", 1_000)
        gone = self.add_runner("proton11", "GE-Proton11-12", 2_000)
        self.manager.set_default(gone)

        self.manager.delete_runner(
            {"path": str(Path(gone).parent.parent), "wine_path": gone})

        default = self.manager.default_wine()
        self.assertEqual(default["wine_path"], first)
        self.assertEqual(default["source"], "first-installed")

    def test_system_wine_is_the_default_without_runners(self):
        system = self.root / "system" / "bin" / "wine"
        system.parent.mkdir(parents=True)
        system.write_text("")
        self.manager = make_manager(self.root, wine_path=str(system))

        default = self.manager.default_wine()
        self.assertEqual(default["wine_path"], str(system))
        self.assertEqual(default["source"], "system")

    def test_nothing_usable(self):
        self.manager = make_manager(
            self.root, wine_path=str(self.root / "missing" / "wine"))
        self.assertEqual(self.manager.default_wine()["source"], "none")
        self.assertEqual(self.manager.default_wine()["wine_path"], "")


class RetireOlderRunnersTests(unittest.TestCase):
    """An update must not leave the previous release behind."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.manager = make_manager(self.root)

    def add_runner(self, build_id: str, version: str) -> dict:
        runner = self.root / "runners" / f"{build_id}-{version}"
        (runner / "bin").mkdir(parents=True)
        wine = runner / "bin" / "wine"
        wine.write_text("")
        (runner / "runner.json").write_text(json.dumps({
            "id": build_id, "label": build_id, "version": version,
            "wine_path": str(wine),
        }), encoding="utf-8")
        return {"id": build_id, "label": build_id, "version": version,
                "wine_path": str(wine), "path": str(runner)}

    def add_bottle(self, name: str, wine_path: str):
        prefix = self.manager.config.bottles_dir / name
        prefix.mkdir(parents=True)
        (prefix / "user.reg").write_text("#arch=win64\n")
        (prefix / "bottle.json").write_text(json.dumps({
            "name": name, "wine_path": wine_path}), encoding="utf-8")
        return Bottle(str(prefix), config=self.manager.config)

    def test_deletes_the_old_version_and_repoints_its_bottles(self):
        old = self.add_runner("soda", "soda-11.0-9")
        new = self.add_runner("soda", "soda-11.0-10")
        bottle = self.add_bottle("game", old["wine_path"])

        records = self.manager.retire_older_runners(
            "soda", new["wine_path"], "soda-11.0-10")

        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["deleted"])
        self.assertEqual(records[0]["bottles"], ["game"])
        self.assertFalse(Path(old["path"]).exists())
        # The repoint is written to bottle.json; a Bottle object created
        # before the update keeps its own copy in memory.
        reloaded = Bottle(str(bottle.path), config=self.manager.config)
        self.assertEqual(reloaded.wine_path, new["wine_path"])
        self.assertEqual([runner["version"]
                          for runner in self.manager.installed()],
                         ["soda-11.0-10"])

    def test_installing_an_older_release_keeps_the_newer_one(self):
        new = self.add_runner("soda", "soda-11.0-10")
        old = self.add_runner("soda", "soda-11.0-9")

        records = self.manager.retire_older_runners(
            "soda", old["wine_path"], "soda-11.0-9")

        self.assertEqual(records, [])
        self.assertTrue(Path(new["path"]).exists())

    def test_other_builds_and_bottles_are_untouched(self):
        old = self.add_runner("soda", "soda-11.0-9")
        proton = self.add_runner("proton11", "GE-Proton11-12")
        new = self.add_runner("soda", "soda-11.0-10")
        other = self.add_bottle("proton-bottle", proton["wine_path"])

        self.manager.retire_older_runners("soda", new["wine_path"],
                                          "soda-11.0-10")

        self.assertTrue(Path(proton["path"]).exists())
        self.assertEqual(other.wine_path, proton["wine_path"])
        self.assertFalse(Path(old["path"]).exists())


if __name__ == "__main__":
    unittest.main()