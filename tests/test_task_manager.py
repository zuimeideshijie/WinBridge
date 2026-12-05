"""Tests for the task manager's selection handling and process naming."""

import os
import tempfile
import unittest
from pathlib import Path

from winbridge.core.wine import Wine


class RunnerEnvironmentTests(unittest.TestCase):
    def test_portable_runner_adds_its_own_libraries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wine-runner"
            (root / "bin").mkdir(parents=True)
            (root / "lib").mkdir()
            wine = root / "bin" / "wine"
            wine.write_text("")

            environment = {"LD_LIBRARY_PATH": "/existing"}
            Wine(str(wine))._apply_runner_env(environment)
            parts = environment["LD_LIBRARY_PATH"].split(":")
            self.assertIn(str(root / "lib"), parts)
            self.assertEqual(parts[-1], "/existing")

    def test_distro_wine_is_left_alone(self):
        from unittest import mock
        environment = {}
        # /usr/bin/wine is a symlink to a portable tree on this machine, so
        # pin the resolved path to a real distro location.
        with mock.patch("winbridge.core.wine.Path.resolve",
                        return_value=Path("/usr/bin/wine")):
            Wine("/usr/bin/wine")._apply_runner_env(environment)
        self.assertNotIn("LD_LIBRARY_PATH", environment)


class ProcessNameTests(unittest.TestCase):
    def test_wine_command_reports_the_exe_name(self):
        self.assertEqual(
            Wine._process_name(["/usr/bin/wine", "C:\\Games\\App\\game.exe"]),
            "game.exe")

    def test_plain_binary_falls_back_to_its_basename(self):
        self.assertEqual(Wine._process_name(["/usr/bin/wineserver"]),
                         "wineserver")


class FakeWine:
    def __init__(self, processes):
        self.processes = processes
        self.queried = []

    def list_processes(self, bottle_path=None):
        self.queried.append(bottle_path)
        return list(self.processes)

    def kill_process(self, pid):
        return True

    wine_path = "/usr/bin/wine"


def make_process(pid: str, cpu: str = "1.0"):
    return {"pid": pid, "name": f"game{pid}.exe", "cpu": cpu,
            "memory": "2.0", "status": "S", "user": "me",
            "exe_path": f"game{pid}.exe"}


class TaskManagerSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PyQt5.QtWidgets import QApplication
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("PyQt5 未安装")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from winbridge.ui.dialogs import TaskManagerDialog
        self.fake = FakeWine([make_process("100"), make_process("200")])
        self.dialog = TaskManagerDialog(self.fake, "/tmp/bottle")
        self.dialog.timer.stop()
        self.addCleanup(self.dialog.close)

    def test_refresh_keeps_the_selected_pid(self):
        self.dialog.process_table.selectRow(1)
        self.assertEqual(self.dialog._selected_pid(), "200")

        # Values change every 3 s; the process list itself does not.
        self.fake.processes = [make_process("100", "9.9"),
                               make_process("200", "8.8")]
        self.dialog.refresh_processes()

        self.assertEqual(self.dialog._selected_pid(), "200")
        self.assertTrue(self.dialog.btn_end.isEnabled())

    def test_selection_disappears_when_the_process_exits(self):
        self.dialog.process_table.selectRow(0)
        self.fake.processes = [make_process("200")]
        self.dialog.refresh_processes()
        self.assertEqual(self.dialog._selected_pid(), "")
        self.assertFalse(self.dialog.btn_end.isEnabled())

    def test_bottle_path_is_passed_to_the_process_list(self):
        self.dialog.refresh_processes()
        self.assertEqual(self.fake.queried[-1], "/tmp/bottle")


class ProcessListingTests(unittest.TestCase):
    """The task manager must not go blind when a game dies badly."""

    PS_HEADER = "USER PID %CPU %MEM VSZ RSS TTY STAT START TIME COMMAND"
    PREFIX = "/home/me/.local/share/winbridge/bottles/\u5e73\u8861\u7403"

    def setUp(self):
        self.wine = Wine("/usr/bin/wine")

    def listing(self, lines, env_prefixes=None, parent_prefixes=None,
                session=None):
        """Run list_processes against a canned `ps aux` output."""
        from unittest import mock
        import subprocess as sp
        env_prefixes = env_prefixes or {}
        parent_prefixes = parent_prefixes or {}
        output = "\n".join([self.PS_HEADER, *lines])
        completed = sp.CompletedProcess(["ps"], 0, output, "")
        with mock.patch("winbridge.core.wine.subprocess.run",
                        return_value=completed), \
             mock.patch.object(Wine, "_process_prefix",
                               staticmethod(lambda pid: env_prefixes.get(
                                   str(pid), ""))), \
             mock.patch.object(Wine, "_parent_prefix",
                               staticmethod(lambda pid: parent_prefixes.get(
                                   str(pid), ""))), \
             mock.patch.object(Wine, "_session_entry",
                               return_value=session or {}):
            return self.wine.list_processes(self.PREFIX)

    def test_an_unreaped_game_is_still_listed(self):
        """A zombie has no environ left; its parent says which bottle it is."""
        line = ("me 300 0.0 0.0 1000 200 ? Z 07:33 0:00 "
                "[Player.exe] <defunct>")
        processes = self.listing([line], parent_prefixes={"300": self.PREFIX})

        self.assertEqual(len(processes), 1)
        self.assertEqual(processes[0]["name"], "Player.exe")
        self.assertEqual(processes[0]["status"], "已退出（未回收）")
        self.assertTrue(processes[0]["zombie"])

    def test_a_live_process_of_this_bottle_is_listed(self):
        line = ("me 400 12.0 1.0 2000 900 ? Sl 07:40 0:12 "
                f"{self.PREFIX}/drive_c/Games/Player.exe")
        processes = self.listing([line], env_prefixes={"400": self.PREFIX})

        self.assertEqual([p["pid"] for p in processes], ["400"])
        self.assertEqual(processes[0]["status"], "睡眠")
        self.assertFalse(processes[0]["zombie"])

    def test_another_bottle_is_not_listed(self):
        line = ("me 500 1.0 1.0 2000 900 ? S 07:40 0:01 "
                "/home/me/other/prefix/drive_c/Game.exe")
        processes = self.listing([line], env_prefixes={"500": "/other"})
        self.assertEqual(processes, [])

    def test_a_leaked_session_shows_up_when_nothing_else_does(self):
        """Only wineserver and the Wine desktop left: still one killable row."""
        session = {"pid": "900", "name": "容器会话（flatpak 沙箱）",
                   "cpu": "0.0", "memory": "0.0", "status": "会话",
                   "user": "me", "exe_path": self.PREFIX,
                   "start_time": "", "session": True}
        processes = self.listing([], session=session)
        self.assertEqual([p["name"] for p in processes],
                         ["容器会话（flatpak 沙箱）"])
        self.assertTrue(processes[0]["session"])

    def test_wine_internals_never_take_the_session_slot(self):
        line = ("me 600 0.0 0.0 1000 100 ? S 07:40 0:00 "
                "C:\\\\windows\\\\system32\\\\services.exe")
        processes = self.listing([line], env_prefixes={"600": self.PREFIX},
                                 session={"pid": "1", "name": "会话"})
        self.assertEqual([p["name"] for p in processes], ["会话"])


class ZombieAncestryTests(unittest.TestCase):
    """Real /proc check: an unreaped process belongs to its session's bottle."""

    def test_a_zombie_under_the_session_is_attributed(self):
        import shutil
        import subprocess
        import time
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "bottles" / "game"
            prefix.mkdir(parents=True)
            # A real ELF, not a shell script: a script's zombie is reported
            # as "[sh] <defunct>", which this test is not about.
            exe = Path(tmp) / "Player.exe"
            shutil.copy("/bin/true", exe)
            exe.chmod(0o755)

            # A holder that starts the game and never waits for it, so the
            # game stays a zombie with an unreadable environment.
            holder = subprocess.Popen(
                ["python3", "-c",
                 f"import subprocess, time; "
                 f"subprocess.Popen(['{exe}']); time.sleep(30)"])
            self.addCleanup(holder.kill)
            # Wait for the child to actually become a zombie; a fixed sleep is
            # flaky on a loaded machine.
            for _ in range(50):
                listing = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(holder.pid)],
                    capture_output=True, text=True).stdout
                if "[Player.exe]" in subprocess.run(
                        ["ps", "-eo", "args"], capture_output=True,
                        text=True).stdout:
                    break
                time.sleep(0.2)

            wine = Wine("/usr/bin/wine")
            with mock.patch.object(Wine, "_session_pids",
                                   return_value=[holder.pid]), \
                 mock.patch.object(Wine, "_process_prefix",
                                   return_value=""):
                processes = wine.list_processes(str(prefix))

            zombies = [item for item in processes if item.get("zombie")]
            # Other tests in this module leave zombies of their own, so look
            # for ours rather than demanding it be the only one.
            self.assertIn("Player.exe", [item["name"] for item in zombies])
            ours = next(item for item in zombies
                        if item["name"] == "Player.exe")
            self.assertEqual(ours["status"], "已退出（未回收）")


class SessionKillTests(unittest.TestCase):
    """Ending one container must not kill the sandboxes of the others."""

    def test_only_the_instances_of_this_prefix_are_signalled(self):
        from unittest import mock
        from winbridge.core import sandbox

        app_id = "io.github.zuimeideshijie.WinBridgeRuntime"
        runtime = sandbox.SandboxRuntime(app_id)
        with mock.patch.object(sandbox, "running_instances",
                               return_value=[10, 20, 30]), \
             mock.patch.object(sandbox, "_carries_prefix",
                               side_effect=lambda pid, prefix: pid == 20), \
             mock.patch.object(sandbox.os, "kill") as kill:
            runtime.kill(bottle_path="/prefix/b")

        kill.assert_called_once_with(20, sandbox.signal.SIGKILL)

    def test_falls_back_to_killing_the_app_when_unknown(self):
        from unittest import mock
        from winbridge.core import sandbox

        app_id = "io.github.zuimeideshijie.WinBridgeRuntime"
        runtime = sandbox.SandboxRuntime(app_id)
        with mock.patch.object(sandbox, "running_instances",
                               return_value=[]), \
             mock.patch.object(sandbox, "_flatpak",
                               return_value="/usr/bin/flatpak"), \
             mock.patch.object(sandbox.subprocess, "run") as run:
            runtime.kill(bottle_path="/prefix/missing")

        self.assertEqual(run.call_args_list[0][0][0][:3],
                         ["/usr/bin/flatpak", "kill",
                          "io.github.zuimeideshijie.WinBridgeRuntime"])


if __name__ == "__main__":
    unittest.main()