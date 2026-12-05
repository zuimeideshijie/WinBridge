"""Wine integration utilities."""

import getpass
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Dict, Optional

from .sandbox import SandboxRuntime, sandbox_for_prefix


# HKLM font table in system.reg. Wine fills it with every host font the first
# time a prefix is created; a bottle that only lists a handful of faces makes
# Chromium-built apps abort before they ever show a window.
_FONT_SECTION = re.compile(
    r"\[Software\\\\Microsoft\\\\Windows NT\\\\CurrentVersion\\\\Fonts\][^\[]*",
    re.DOTALL,
)
# A freshly created prefix lists thousands of host faces; anything this small
# means our own font registration wiped the table.
_MIN_FONT_ENTRIES = 200


# CJK font candidates on the host (in priority order).
# These get symlinked into each bottle's drive_c/windows/Fonts/ so that
# Wine applications can render Chinese/Japanese/Korean characters.
_HOST_CJK_FONTS = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
]

# Core Latin fonts from the host that Wine apps commonly expect.
_HOST_CORE_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuMono.ttf",
]


# Where a Wine tree keeps the 32-bit (i386) Windows binaries. A Wine that was
# built — or packaged, as Debian's wine64 without wine32:i386 — without them
# cannot load `C:\\windows\\syswow64\\*` at all, and every 32-bit installer
# then dies with
#   wine: failed to load L"\\??\\C:\\windows\\syswow64\\ntdll.dll"
#   error c0000135
_I386_PE_DIRS = (
    "lib/wine/i386-windows",
    "lib64/wine/i386-windows",
    "lib/x86_64-linux-gnu/wine/i386-windows",
    "lib/i386-linux-gnu/wine/i386-windows",
)
_SYSTEM_I386_PE_DIRS = (
    "/usr/lib/i386-linux-gnu/wine/i386-windows",
    "/usr/lib32/wine/i386-windows",
    "/usr/lib/wine/i386-windows",
)
# A win64 prefix normally has more than a thousand files in syswow64. A prefix
# created while Wine had no i386 half at all gets a handful of them and then
# fails every 32-bit program with `c0000135` even after wine32 is installed.
SYSWOW64_MIN_FILES = 200


def _sandbox_env(environment: Dict[str, str]) -> Dict[str, str]:
    """Wine variables a sandboxed run has to re-export inside the sandbox.

    `flatpak run` does not forward arbitrary environment variables, so the
    ones Wine itself reads are passed explicitly.
    """
    return {k: v for k, v in environment.items()
            if k.startswith("WINE") and v is not None}


class Wine:
    """Wine binary wrapper."""

    def __init__(self, wine_path: str = "/usr/bin/wine"):
        self.wine_path = wine_path
        self._version = None

    @property
    def version(self) -> str:
        if self._version is None:
            try:
                result = subprocess.run(
                    [self.wine_path, "--version"],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=10,
                    env=self._base_env()
                )
                self._version = result.stdout.strip() or "unknown"
            except Exception:
                self._version = "unknown"
        return self._version

    @property
    def is_valid(self) -> bool:
        return Path(self.wine_path).exists()

    @property
    def wineserver_path(self) -> str:
        p = Path(self.wine_path)
        ws = p.parent / "wineserver"
        if ws.exists():
            return str(ws)
        return "wineserver"

    def _base_env(self) -> Dict[str, str]:
        """Process environment including a portable runner's own libraries.

        Kron4ek/Wine-GE/Proton trees keep their shared libraries in
        ``<root>/lib`` next to ``bin/wine``. A distro Wine does not need this
        (and must not get it — /usr paths would leak into the sandbox), so the
        extra path is only added for self-contained trees.
        """
        environment = os.environ.copy()
        self._apply_runner_env(environment)
        return environment

    def environment(self) -> Dict[str, str]:
        """Public copy of the environment a Wine invocation needs."""
        return self._base_env()

    def _apply_runner_env(self, environment: Dict[str, str]):
        try:
            real = Path(self.wine_path).resolve()
        except (OSError, RuntimeError):
            return
        root = real.parent.parent
        if str(root).startswith("/usr") or str(root) == "/":
            return
        lib_dirs = [root / "lib", root / "lib64",
                    root / "lib" / "x86_64-linux-gnu"]
        lib_dirs = [str(path) for path in lib_dirs if path.is_dir()]
        if not lib_dirs:
            return
        existing = environment.get("LD_LIBRARY_PATH", "")
        parts = lib_dirs + ([existing] if existing else [])
        environment["LD_LIBRARY_PATH"] = ":".join(parts)

    def _sandbox(self, bottle_path: str = None,
                 mode: str = "") -> Optional[SandboxRuntime]:
        """Sandbox runtime for a prefix (None means: run on the host).

        `mode` overrides the bottle.json lookup for calls made before the
        prefix has a bottle.json (container creation).
        """
        if mode == "flatpak":
            runtime = SandboxRuntime()
            return runtime if runtime.available() else None
        if not bottle_path:
            return None
        return sandbox_for_prefix(str(bottle_path))

    def run(self, bottle_path: str, executable: str,
            args: list = None, workdir: str = None,
            env: dict = None, wait: bool = True) -> subprocess.Popen:
        """Run a command in a Wine bottle environment."""
        environment = self._base_env()
        environment["WINEPREFIX"] = bottle_path
        environment["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d"
        if env:
            environment.update(env)

        cmd = [self.wine_path, executable]
        if args:
            cmd.extend(args)

        runtime = self._sandbox(bottle_path)
        if runtime is not None:
            cmd = runtime.command(cmd, self.wine_path,
                                  _sandbox_env(environment))

        if wait:
            return subprocess.run(
                cmd, env=environment, cwd=workdir,
                capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=300
            )
        # Nobody reads the pipes of a detached program, so a chatty one (Wine
        # logs every fixme) would block once the 64 KB buffer fills.
        return subprocess.Popen(
            cmd, env=environment, cwd=workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def run_cmd(self, bottle_path: str, wine_cmd: str,
                env: dict = None, timeout: int = 120) -> subprocess.CompletedProcess:
        """Run a Wine command string in a bottle."""
        environment = self._base_env()
        environment["WINEPREFIX"] = bottle_path
        if env:
            environment.update(env)

        cmd = f"{shlex.quote(self.wine_path)} {wine_cmd}"
        runtime = self._sandbox(bottle_path)
        if runtime is not None:
            cmd = f"{shlex.quote(runtime.visible_wine(self.wine_path))} {wine_cmd}"
            return subprocess.run(
                runtime.shell_command(cmd, self.wine_path,
                                      _sandbox_env(environment)),
                env=environment,
                capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout
            )
        return subprocess.run(
            cmd, env=environment, shell=True,
            capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout
        )

    def boot(self, bottle_path: str, wait: bool = True) -> subprocess.CompletedProcess:
        """Boot the Wine server for a bottle."""
        return self.run_cmd(bottle_path, "wineboot", timeout=60)

    def reg(self, bottle_path: str, reg_file: str) -> subprocess.CompletedProcess:
        """Import a .reg file into the bottle registry."""
        return self.run_cmd(bottle_path, f"regedit /S {shlex.quote(reg_file)}")

    def set_win_version(self, bottle_path: str, version: str):
        """Set Windows version for a bottle."""
        env = {"WINEDLLOVERRIDES": ""}
        self.run_cmd(bottle_path, f"winecfg -v {version}", env=env)

    def kill(self, bottle_path: str = None):
        """Kill Wine processes and wait for wineserver to fully exit.

        `wineserver -k` only *requests* shutdown — the wineserver and its
        child processes (services.exe, winedevice.exe, …) need time to
        actually exit and release their file handles. Without waiting, a
        subsequent rmtree of the prefix can silently fail, leaving a
        residual directory that list_bottles() will show as a bottle again.

        If the wineserver is still alive after -w times out, SIGKILL it:
        a live wineserver flushes the registry back to disk on exit and
        would recreate system.reg/user.reg — and the directory — right
        after we deleted it.
        """
        env = self._base_env()
        if bottle_path:
            env["WINEPREFIX"] = bottle_path
        runtime = self._sandbox(bottle_path) if bottle_path else None
        try:
            self._run_wineserver(["-k"], env, runtime, bottle_path, timeout=10)
            try:
                # -w blocks until the wineserver has fully shut down
                self._run_wineserver(["-w"], env, runtime, bottle_path,
                                     timeout=30)
            except subprocess.TimeoutExpired:
                # Still alive — force-kill the wineserver for this prefix
                if runtime is not None:
                    # A sandboxed wineserver lives in another PID namespace,
                    # so the host cannot signal it: drop that instance.
                    runtime.kill(bottle_path=bottle_path)
                else:
                    self._force_kill_wineserver(bottle_path)
        except subprocess.TimeoutExpired:
            if runtime is not None:
                runtime.kill(bottle_path=bottle_path)
            else:
                self._force_kill_wineserver(bottle_path)
        except Exception:
            pass

    def _run_wineserver(self, args, env, runtime=None, bottle_path=None,
                        timeout: int = 10):
        """Run `wineserver <args>`, inside the sandbox when the bottle needs it."""
        cmd = [self.wineserver_path, *args]
        if runtime is not None:
            # Inside the sandbox the wineserver has to be addressed through
            # its real path too (/usr/bin is the runtime, not the host).
            wine_bin = Path(runtime.visible_wine(self.wine_path))
            cmd = [str(wine_bin.parent / "wineserver"), *args]
            cmd = runtime.command(cmd, self.wine_path, _sandbox_env(env))
        return subprocess.run(cmd, env=env, capture_output=True,
                              timeout=timeout)

    def _force_kill_wineserver(self, bottle_path: str = None):
        """SIGKILL the wineserver(s) for a prefix (fallback after -w timeout).

        A wineserver that is killed with SIGKILL cannot flush the registry,
        so the deleted prefix directory won't be recreated afterwards.
        """
        try:
            import signal
            for pid in self._find_wineserver_pids(bottle_path):
                try:
                    os.kill(pid, signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
        except Exception:
            pass

    def _find_wineserver_pids(self, bottle_path: str = None) -> list:
        """Find wineserver process PIDs (optionally for a specific prefix)."""
        pids = []
        try:
            result = subprocess.run(
                ["ps", "-eo", "pid,args"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=10)
            for line in result.stdout.splitlines()[1:]:
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                pid, args = parts[0], parts[1]
                if "wineserver" not in args:
                    continue
                if bottle_path:
                    # Only kill wineservers rooted at this prefix
                    cwd = os.readlink(f"/proc/{pid}/cwd") if os.path.exists(f"/proc/{pid}/cwd") else ""
                    prefix = self._wineserver_prefix(pid)
                    if prefix != bottle_path and cwd != bottle_path:
                        continue
                pids.append(int(pid))
        except Exception:
            pass
        return pids

    def _wineserver_prefix(self, pid: int) -> str:
        """Read WINEPREFIX from a process's environment."""
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                for item in f.read().split(b"\0"):
                    if item.startswith(b"WINEPREFIX="):
                        return item.split(b"=", 1)[1].decode("utf-8", "ignore")
        except OSError:
            pass
        return ""

    def i386_payload_dir(self) -> Optional[Path]:
        """Directory holding this Wine's i386 Windows binaries, or None."""
        if not Path(self.wine_path).exists():
            # A path that is not a Wine at all must not inherit the system's
            # answer — callers use None to mean "this one cannot run 32-bit".
            return None
        try:
            root = Path(self.wine_path).resolve().parent.parent
        except (OSError, RuntimeError):
            return None
        candidates = [root / relative for relative in _I386_PE_DIRS]
        # Debian/Ubuntu install the binary into /usr/bin and the payloads into
        # /usr/lib/<triplet>/wine, so the multiarch dirs only belong to the
        # search for the distro package. A downloaded runner is judged by its
        # own tree — otherwise a 64-bit-only build would look like it can run
        # 32-bit code just because the system happens to ship wine32.
        if str(root) == "/usr" or str(root).startswith("/usr/"):
            candidates += [Path(absolute)
                           for absolute in _SYSTEM_I386_PE_DIRS]
        for directory in candidates:
            if (directory / "ntdll.dll").is_file():
                return directory
        return None

    def supports_32bit(self) -> bool:
        """Can this Wine run 32-bit (i386) Windows programs?

        Debian and Ubuntu ship the 64-bit half as `wine64` and the 32-bit half
        as `wine32:i386`; a machine with only the former still creates win64
        prefixes that look fine and then fail on every 32-bit payload with
        `error c0000135`. Probing the tree is enough — Wine has no i386
        fallback when those files are absent.

        Not cached: installing wine32 has to take effect without a restart.
        """
        return self.i386_payload_dir() is not None

    def syswow64_dir(self, bottle_path: str) -> Path:
        return Path(bottle_path) / "drive_c" / "windows" / "syswow64"

    def prefix_32bit_state(self, bottle_path: str) -> str:
        """How well this prefix can run 32-bit code.

        ``"ok"`` the 32-bit half is there, ``"broken_prefix"`` the Wine itself
        can do 32-bit but this prefix was built without it, ``"no_wine32"`` the
        Wine has no i386 payload at all, ``"win32"`` a pure 32-bit prefix
        (nothing to check), ``"missing"`` no prefix yet.
        """
        prefix = Path(bottle_path)
        if not (prefix / "drive_c" / "windows" / "system32").is_dir():
            return "missing"
        arch = self.get_prefix_arch(bottle_path)
        if arch == "win32":
            return "win32"
        if not self.supports_32bit():
            return "no_wine32"
        syswow64 = self.syswow64_dir(bottle_path)
        try:
            files = [entry for entry in syswow64.iterdir()]
        except OSError:
            files = []
        if not (syswow64 / "ntdll.dll").is_file():
            return "broken_prefix"
        if len(files) < SYSWOW64_MIN_FILES:
            return "broken_prefix"
        return "ok"

    def repair_32bit_prefix(self, bottle_path: str,
                            progress_callback: Callable = None,
                            cancel_event=None) -> tuple:
        """Rebuild the prefix's 32-bit half in place.

        Wine fills ``syswow64`` while creating a prefix; a prefix made before
        wine32 was installed keeps a stub of it, and ``wineboot -u`` alone does
        not re-populate an existing directory. So the repair drops the
        half-built directory and lets wineboot lay it down again, then asks a
        real 32-bit program whether it works — the only check that counts.

        Returns ``(ok, message)``.
        """
        prefix = Path(bottle_path)
        windows = prefix / "drive_c" / "windows"
        syswow64 = self.syswow64_dir(bottle_path)
        if not (windows / "system32").is_dir():
            return False, "这个容器还没有可用的前缀"

        def report(value: int, message: str):
            if progress_callback:
                progress_callback(value, 100, message)

        if cancel_event is not None and cancel_event.is_set():
            return False, "已取消"
        report(5, "正在结束容器的 Wine 会话...")
        self.kill(bottle_path)

        # Only ever drop a directory that really is a prefix's syswow64.
        if syswow64.exists():
            report(20, "正在移除残缺的 syswow64...")
            shutil.rmtree(syswow64, ignore_errors=True)
            if syswow64.exists() and any(syswow64.iterdir()):
                return False, f"无法删除 {syswow64}，请先关闭容器里正在运行的程序"

        report(45, "正在重建 32 位系统文件（wineboot -u）...")
        try:
            self.run_cmd(bottle_path, "wineboot -u", timeout=300)
        except Exception as error:  # noqa: BLE001 - surfaced to the dialog
            return False, f"wineboot 执行失败：{error}"

        if not syswow64.is_dir():
            # `wineboot -u` only lays syswow64 down while *creating* a prefix,
            # so an existing prefix never gets it back. Build a throwaway
            # prefix with the same Wine and copy the 32-bit system files over.
            report(55, "wineboot 不会重铺 syswow64，改用新建临时前缀复制…")
            copied, problem = self._copy_syswow64_from_fresh_prefix(
                bottle_path, progress_callback, cancel_event)
            if problem:
                return False, problem
            if copied:
                report(70, f"已从新前缀复制 {copied} 个 32 位系统文件")
        # `wine cmd` would run the 64-bit cmd.exe; the syswow64 one is the
        # only proof that 32-bit code loads.
        # run_cmd takes a command string (not argv) that goes through
        # `bash -c`, so the DOS path uses forward slashes — backslashes would
        # be eaten by the shell and Wine would be asked for `C:windows...`.
        result = self.run_cmd(bottle_path,
                              "C:/windows/syswow64/cmd.exe /c echo ok32",
                              timeout=120)
        output = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0 or "ok32" not in output:
            detail = "\n".join(
                line for line in output.splitlines()
                if line.startswith(("wine:", "err:")))[:400]
            return False, ("重建之后 32 位程序仍然起不来。"
                           + (f"\n{detail}" if detail else ""))

        files = len(list(syswow64.iterdir())) if syswow64.exists() else 0
        report(100, "32 位半边已重建")
        return True, f"syswow64 已重新生成（{files} 个文件），32 位程序可以启动了"

    def _copy_syswow64_from_fresh_prefix(self, bottle_path: str,
                                         progress_callback=None,
                                         cancel_event=None) -> tuple:
        """Rebuild the prefix's 32-bit system files from a throwaway prefix.

        Only files that are missing are copied into `system32`, so DLLs the
        user installed there (DXVK, VC++ runtimes) survive; `syswow64` itself
        is restored wholesale because a broken prefix has almost nothing in it.

        Returns (copied_count, error_message).
        """
        with tempfile.TemporaryDirectory(prefix="winbridge-syswow64-") as temp:
            fresh = Path(temp)
            environment = self._base_env()
            environment["WINEPREFIX"] = str(fresh)
            environment["WINEARCH"] = "win64"
            environment["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d"
            report = lambda message: (progress_callback(60, 100, message)
                                      if progress_callback else None)
            report("正在用同一个 Wine 建临时前缀（约 1 分钟）...")
            try:
                result = subprocess.run(
                    [self.wine_path, "wineboot", "-u"], env=environment,
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=600)
            except Exception as error:  # noqa: BLE001
                return 0, f"临时前缀创建失败：{error}"
            source = fresh / "drive_c" / "windows" / "syswow64"
            if not source.is_dir() or not (source / "ntdll.dll").is_file():
                return 0, ("临时前缀也没有 syswow64——这个 Wine 装不上 32 位半边，"
                           "请改用自带 32 位的运行时或新建容器")
            if cancel_event is not None and cancel_event.is_set():
                return 0, "已取消"

            target = Path(bottle_path) / "drive_c" / "windows" / "syswow64"
            copied = 0
            try:
                target.mkdir(parents=True, exist_ok=True)
                for entry in source.iterdir():
                    if entry.is_file():
                        shutil.copy2(str(entry), str(target / entry.name))
                        copied += 1
                # system32: only fill the holes, never overwrite installed DLLs
                system32 = Path(bottle_path) / "drive_c" / "windows" / "system32"
                for entry in (fresh / "drive_c" / "windows" / "system32"
                              ).iterdir():
                    if entry.is_file() and not (system32 / entry.name).exists():
                        shutil.copy2(str(entry), str(system32 / entry.name))
                        copied += 1
            except OSError as error:
                return copied, f"复制 32 位系统文件失败：{error}"
            return copied, ""

    def get_prefix_arch(self, bottle_path: str) -> str:
        """Detect bottle architecture."""
        reg_dir = Path(bottle_path)
        if (reg_dir / "user.reg").exists():
            with open(reg_dir / "user.reg", "r", encoding="utf-8",
                      errors="ignore") as f:
                content = f.read()
                if "#arch=win64" in content:
                    return "win64"
                elif "#arch=win32" in content:
                    return "win32"
        return "unknown"

    def get_prefix_windows_version(self, bottle_path: str) -> str:
        """Read Windows version from bottle registry."""
        try:
            result = self.run_cmd(bottle_path,
                                  'reg query "HKLM\\Software\\Microsoft\\Windows\\CurrentVersion" /v ProductName')
            if result.returncode == 0:
                for line in result.stdout.split("\n"):
                    if "ProductName" in line:
                        parts = line.split()
                        if len(parts) >= 3:
                            return " ".join(parts[2:])
        except Exception:
            pass
        return "unknown"

    def create_prefix(self, bottle_path: str, arch: str = "win64",
                      sandbox: str = "") -> bool:
        """Create a new Wine prefix (bottle).

        `sandbox` selects the runtime for this creation only ("flatpak" or
        "" for the host): the prefix has no bottle.json yet, so the usual
        per-bottle lookup cannot answer.
        """
        environment = self._base_env()
        environment["WINEPREFIX"] = bottle_path
        environment["WINEARCH"] = arch
        environment["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d"

        runtime = self._sandbox(mode=sandbox)
        cmd = [self.wine_path, "wineboot", "-u"]
        if runtime is not None:
            cmd = runtime.command(cmd, self.wine_path,
                                  _sandbox_env(environment))

        try:
            result = subprocess.run(
                cmd,
                env=environment,
                capture_output=True, text=True,
                    encoding="utf-8", errors="replace",
                timeout=120
            )
            # Let the wineserver flush system.reg before inject_fonts() edits
            # it — otherwise its in-memory copy overwrites the font table.
            self._stop_prefix(bottle_path, sandbox=sandbox)
            return result.returncode == 0
        except subprocess.TimeoutExpired:
            return False
        except Exception:
            return False

    def _stop_prefix(self, bottle_path: str, sandbox: str = ""):
        """Shut the bottle's wineserver down and wait for it to flush."""
        environment = os.environ.copy()
        environment["WINEPREFIX"] = bottle_path
        runtime = self._sandbox(bottle_path, mode=sandbox)
        for args in (["-k"], ["-w"]):
            try:
                self._run_wineserver(args, environment, runtime, bottle_path,
                                     timeout=90)
            except Exception:
                pass

    def _host_font_table(self) -> str:
        """Font table Wine writes for a brand new prefix.

        Existing prefixes never regenerate it, so a bottle whose table was
        overwritten has to borrow the table of a throwaway prefix.
        """
        tmp = tempfile.mkdtemp(prefix="winbridge-fonts-")
        try:
            environment = self._base_env()
            environment["WINEPREFIX"] = tmp
            environment["WINEARCH"] = "win64"
            environment["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d"
            subprocess.run([self.wine_path, "wineboot", "-i"], env=environment,
                           capture_output=True, timeout=180)
            self._stop_prefix(tmp)
            reg = Path(tmp) / "system.reg"
            if not reg.exists():
                return ""
            match = _FONT_SECTION.search(reg.read_text(encoding="utf-8",
                                                       errors="replace"))
            return match.group(0) if match else ""
        except Exception:
            return ""
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def inject_fonts(self, bottle_path: str) -> int:
        """Symlink host CJK + core Latin fonts into the bottle.

        Wine applications often render Chinese/Japanese/Korean characters
        as boxes (tofu) because a fresh prefix only ships a single Latin
        fallback font. Linking the host Noto CJK / WenQuanYi fonts into
        drive_c/windows/Fonts/ makes them visible to Wine.

        After linking, every font in drive_c/windows/Fonts/ is also
        registered into the Wine registry (HKLM\\...\\Fonts). GDI-based
        apps that enumerate fonts through the registry — not the
        filesystem — otherwise render ALL text as boxes, even English.

        Returns the number of fonts successfully linked.
        """
        fonts_dir = Path(bottle_path) / "drive_c" / "windows" / "Fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)

        linked = 0
        for host_font in _HOST_CJK_FONTS + _HOST_CORE_FONTS:
            src = Path(host_font)
            if not src.exists():
                continue
            dst = fonts_dir / src.name
            if dst.exists() or dst.is_symlink():
                linked += 1
                continue
            try:
                os.symlink(str(src), str(dst))
                linked += 1
            except OSError:
                # symlinks may be unsupported on some filesystems; copy instead
                try:
                    shutil.copy2(str(src), str(dst))
                    linked += 1
                except OSError:
                    pass

        # Register every font in the bottle's Fonts directory into the
        # Wine registry so GDI apps can enumerate them. This is the fix
        # for "all text renders as boxes" — wine ships fonts only as
        # files, but apps query the registry for the font table.
        self.register_all_fonts(bottle_path)
        return linked

    def register_all_fonts(self, bottle_path: str) -> int:
        """Register every font file in the bottle's Fonts dir into the
        Wine registry. Returns the number of fonts registered.

        Writes directly to the bottle's system.reg file instead of spawning
        `wine reg add` per font (118 fonts × 1 wineboot = hangs the UI).
        Wine reads this file on next boot; no subprocess needed.
        """
        fonts_dir = Path(bottle_path) / "drive_c" / "windows" / "Fonts"
        if not fonts_dir.exists():
            return 0
        # Collect all font entries first (single pass over the directory)
        entries = []
        for font_file in fonts_dir.iterdir():
            if not font_file.is_file():
                continue
            ext = font_file.suffix.lower()
            if ext not in (".ttf", ".ttc", ".otf"):
                continue
            face_name = font_file.stem
            # system.reg uses double-backslash escaping in paths
            win_path = f"C:\\\\windows\\\\Fonts\\\\{font_file.name}"
            entries.append((face_name, win_path))
        if not entries:
            return 0

        # Write all entries to system.reg in one shot. The Fonts key lives
        # under HKLM\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts
        # which wine stores in system.reg (not user.reg) as a [Software\\...] section.
        system_reg = Path(bottle_path) / "system.reg"
        try:
            # Write only while the wineserver is down: it keeps the registry in
            # memory and would flush its own copy over our table on exit.
            self._stop_prefix(bottle_path)

            existing = ""
            if system_reg.exists():
                existing = system_reg.read_text(encoding="utf-8", errors="replace")

            current = _FONT_SECTION.search(existing)
            table = {}
            header = ("[Software\\\\Microsoft\\\\Windows NT\\\\CurrentVersion\\\\Fonts]"
                      " 1785670878\n")
            if current:
                header = current.group(0).splitlines(True)[0]
                for line in current.group(0).splitlines()[1:]:
                    m = re.match(r'^"(.+)"="(.*)"$', line.strip())
                    if m:
                        table[m.group(1)] = m.group(2)

            if len(table) < _MIN_FONT_ENTRIES:
                # The table lost the host fonts Wine registered at creation
                # time; borrow them from a throwaway prefix.
                host_block = self._host_font_table()
                host_lines = host_block.splitlines()[1:] if host_block else []
                if host_lines and not table:
                    header = host_block.splitlines(True)[0] if host_block else header
                for line in host_lines:
                    m = re.match(r'^"(.+)"="(.*)"$', line.strip())
                    if m:
                        table[m.group(1)] = m.group(2)

            for face_name, win_path in entries:
                # reg file format: "Name (TrueType)"="C:\\windows\\Fonts\\file.ttf"
                table[f"{face_name} (TrueType)"] = win_path

            block = header + "".join(f'"{k}"="{v}"\n' for k, v in table.items())
            # Use a function replacement — a plain string replacement would let
            # re.sub collapse the "\\" escapes and corrupt the section.
            merged = (_FONT_SECTION.sub(lambda m: block, existing)
                      if current else existing + "\n" + block)

            system_reg.write_text(merged, encoding="utf-8")
            return len(entries)
        except Exception:
            # Fallback: best-effort per-font via subprocess (slow but safe)
            registered = 0
            for face_name, win_path in entries:
                if self.register_font(bottle_path, face_name, win_path):
                    registered += 1
            return registered

    def register_font(self, bottle_path: str,
                      font_name: str, file_name: str) -> bool:
        """Register a font file in the Wine registry (HKLM\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts).

        This makes the linked font visible to GDI-based applications that
        enumerate installed fonts through the registry rather than the
        filesystem.
        """
        env = self._base_env()
        env["WINEPREFIX"] = bottle_path
        env["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d"
        cmd = [self.wine_path, "reg", "add",
               "HKLM\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Fonts",
               "/v", f"{font_name} (TrueType)",
               "/t", "REG_SZ",
               "/d", file_name,
               "/f"]
        runtime = self._sandbox(bottle_path)
        if runtime is not None:
            cmd = runtime.command(cmd, self.wine_path, _sandbox_env(env))
        try:
            result = subprocess.run(
                cmd,
                env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30
            )
            return result.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _process_prefix(pid: str) -> str:
        """WINEPREFIX of a running process ("" when unreadable)."""
        try:
            with open(f"/proc/{pid}/environ", "rb") as handle:
                for item in handle.read().split(b"\0"):
                    if item.startswith(b"WINEPREFIX="):
                        return item.split(b"=", 1)[1].decode("utf-8", "ignore")
        except OSError:
            pass
        return ""

    @staticmethod
    def _parent_prefix(pid: str, levels: int = 3) -> str:
        """WINEPREFIX of an ancestor process.

        A zombie has no environment left, but the wineserver or the sandbox
        wrapper that spawned it still carries WINEPREFIX — that is how a
        half-dead game can still be attributed to its own bottle.
        """
        current = str(pid)
        for _ in range(levels):
            try:
                stat = Path(f"/proc/{current}/stat").read_text(
                    encoding="utf-8", errors="replace")
                # comm may contain spaces/parentheses, so parse from the
                # last ')': the fields after it are state, ppid, …
                ppid = stat.rsplit(")", 1)[1].split()[1]
            except (OSError, IndexError):
                return ""
            prefix = Wine._process_prefix(ppid)
            if prefix:
                return prefix
            current = ppid
        return ""

    def _session_pids(self, bottle_path: str) -> list:
        """PIDs that own this bottle's Wine session.

        The wineserver for host bottles, plus the sandbox instances for
        flatpak ones: a process whose own environment is unreadable (a
        zombie, or anything inside the sandbox wrapper) is attributed to the
        bottle through its ancestors.
        """
        pids = self._find_wineserver_pids(bottle_path)
        runtime = self._sandbox(bottle_path)
        if runtime is not None:
            from .sandbox import instance_pids_for_prefix
            pids = list(dict.fromkeys(
                pids + instance_pids_for_prefix(bottle_path, runtime.app_id)))
        return pids

    @staticmethod
    def _ancestor_pids(pid: str, levels: int = 6) -> list:
        """PIDs this process was started under, nearest ancestor first."""
        chain: list = []
        current = str(pid)
        for _ in range(levels):
            try:
                stat = Path(f"/proc/{current}/stat").read_text(
                    encoding="utf-8", errors="replace")
                # comm may contain spaces/parentheses, so parse from the
                # last ')': the fields after it are state, ppid, …
                parent = stat.rsplit(")", 1)[1].split()[1]
            except (OSError, IndexError):
                break
            if parent in ("0", "1") or parent in chain:
                break
            chain.append(parent)
            current = parent
        return chain

    @staticmethod
    def _process_status(stat: str) -> str:
        """Readable state for the task manager's 状态 column."""
        labels = {
            "R": "运行中", "S": "睡眠", "D": "等待中", "Z": "已退出（未回收）",
            "T": "已停止", "t": "已停止", "I": "空闲", "X": "已退出",
        }
        if not stat:
            return ""
        return labels.get(stat[0], stat)

    @staticmethod
    def _process_name(argv: list) -> str:
        """User-facing program name for one ``ps`` command line."""
        for arg in argv:
            lowered = arg.lower()
            if lowered.endswith((".exe", ".msi", ".bat", ".cmd")):
                return arg.replace("\\", "/").rsplit("/", 1)[-1]
        if argv:
            return Path(argv[0]).name
        return ""

    def list_processes(self, bottle_path: str = None) -> list:
        """List the user-facing processes of one bottle.

        ``WINEPREFIX`` is read from ``/proc/<pid>/environ`` instead of
        trusting the command line: a bottle must not show (or kill) another
        bottle's programs. Flatpak does not hide these processes from the
        host on this setup, and they carry the same WINEPREFIX, which is what
        makes the task manager work for sandboxed bottles too.
        """
        internal = {
            "wineserver", "winedevice", "services.exe", "plugplay.exe",
            "explorer.exe", "rpcss.exe", "svchost.exe", "winecfg.exe",
            "wineboot.exe", "winebrowser.exe", "winemenubuilder.exe",
            "start.exe", "conhost.exe", "bwrap", "flatpak",
            "xdg-dbus-proxy", "flatpak-session-helper",
        }
        wanted_prefix = ""
        if bottle_path:
            try:
                wanted_prefix = os.path.realpath(bottle_path)
            except OSError:
                wanted_prefix = str(bottle_path)

        session_pids = None
        try:
            result = subprocess.run(
                ["ps", "aux", "--sort=-%cpu"],
                capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10
            )
            processes = []
            for line in result.stdout.split("\n")[1:]:
                if not line.strip():
                    continue
                parts = line.split(None, 10)
                if len(parts) < 11:
                    continue
                user, pid, cpu, mem, vsz, rss, tty, stat, start, elapsed, cmd = parts
                low = cmd.lower()
                if not any(token in low for token in
                           ("wine", ".exe", ".msi", ".bat", ".cmd")):
                    continue
                try:
                    argv = shlex.split(cmd)
                except ValueError:
                    argv = cmd.split()
                # Launcher shells/bwrap carry the whole inner command
                # (including "game.exe") in one argument; they are not the
                # program itself.
                argv0 = Path(argv[0]).name.lower() if argv else ""
                if argv0 in ("bash", "sh", "dash", "timeout", "env", "setsid",
                             "nohup", "bwrap", "flatpak", "xdg-dbus-proxy",
                             "flatpak-session-helper"):
                    continue
                name = self._process_name(argv)
                # ps prints an unreaped process as "[name.exe] <defunct>".
                if name.startswith("[") and name.endswith("]"):
                    name = name[1:-1]
                lowered = name.lower()
                if not name or lowered in internal:
                    continue
                if name.startswith(("C:", "c:", "prefetch:")):
                    continue

                if wanted_prefix:
                    prefix = self._process_prefix(pid)
                    if not prefix and stat.startswith("Z"):
                        # A zombie has no environment left. Its own parent
                        # may be unreadable too (everything inside the
                        # sandbox is), so fall back to "is it running under
                        # this bottle's session?".
                        prefix = self._parent_prefix(pid)
                        if not prefix:
                            if session_pids is None:
                                session_pids = self._session_pids(bottle_path)
                            if set(self._ancestor_pids(pid)) & {
                                    str(value) for value in session_pids}:
                                prefix = wanted_prefix
                    if prefix:
                        if os.path.realpath(prefix) != wanted_prefix:
                            continue
                    elif wanted_prefix not in cmd:
                        continue

                processes.append({
                    "pid": pid,
                    "zombie": stat.startswith("Z"),
                    "cpu": cpu,
                    "memory": mem,
                    "name": name,
                    "exe_path": cmd,
                    "user": user,
                    "status": self._process_status(stat),
                    "start_time": start,
                })
            if bottle_path and not processes:
                session = self._session_entry(bottle_path)
                if session:
                    processes.append(session)
            return processes
        except Exception:
            return []

    def _session_entry(self, bottle_path: str) -> dict:
        """A row for a container session that has no visible program left.

        When a game dies inside the sandbox, Wine's desktop window stays on
        screen black and "没有响应" while only the sandbox instance and the
        wineserver are left. The task manager used to answer "进程数: 0" for
        that state, so the user had nothing to end; this row makes the leaked
        session killable.
        """
        runtime = self._sandbox(bottle_path)
        pids = self._session_pids(bottle_path)
        if not pids:
            return {}
        # Short enough for the name column; the tooltip carries the prefix.
        name = "容器会话（沙箱）" if runtime is not None else "容器会话（桌面）"
        try:
            user_name = getpass.getuser()
        except OSError:
            user_name = ""
        return {
            "pid": str(pids[0]),
            "cpu": "0.0",
            "memory": "0.0",
            "name": name,
            "exe_path": str(bottle_path),
            "user": user_name,
            "status": "会话",
            "start_time": "",
            "session": True,
        }

    def kill_process(self, pid: str) -> bool:
        """Kill a process by PID (works for sandboxed ones too)."""
        try:
            os.kill(int(pid), 9)
            return True
        except (OSError, ValueError):
            return False