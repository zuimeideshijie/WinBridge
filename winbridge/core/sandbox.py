"""Run Wine inside a flatpak sandbox with its own graphics stack.

A bottle can be marked `"sandbox": "flatpak"` in bottle.json. Its Wine
processes then run through a small flatpak app that only provides the
runtime's libraries (Mesa/glvnd/Vulkan), while the prefix, the Wine binary
and every program still live on the host at their usual paths.

The point is driver isolation: when the host graphics stack breaks an old
D3D game, the sandbox's newer Mesa makes it work without touching the
system packages.
"""

import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

APP_ID = "io.github.zuimeideshijie.WinBridgeRuntime"
# A server socket directory younger than this may still belong to a wineserver
# that is starting up, so it is never pruned.
STALE_SERVER_AGE = 3.0
# Extensions that carry the sandbox's Mesa. They are deployed by flatpak
# next to the runtime, and their `files/lib` is what Wine needs to see.
GL_EXTENSIONS = ("org.freedesktop.Platform.GL.default",
                 "org.freedesktop.Platform.GL32.default")


def _flatpak() -> Optional[str]:
    return shutil.which("flatpak")


def _run(argv: List[str], timeout: int = 20) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout)
    except Exception:
        return subprocess.CompletedProcess(argv, 1, "", "")


def running_instances(app_id: str = APP_ID) -> List[int]:
    """Host PIDs of the live sandbox instances of one app."""
    flatpak = _flatpak()
    if not flatpak:
        return []
    result = _run([flatpak, "ps", f"--app={app_id}", "--columns=pid"])
    pids: List[int] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def _carries_prefix(pid: int, prefix: str) -> bool:
    """Does this process' own command line export that WINEPREFIX?

    The instance wrapper is started as `bash -c 'export WINEPREFIX=…; …'`,
    so the prefix is in /proc/<pid>/cmdline even though the wrapper's
    environment is not readable from the host.
    """
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode(
            "utf-8", "ignore")
    except OSError:
        return False
    return prefix in cmdline


def instance_pids_for_prefix(prefix: str,
                            app_id: str = APP_ID) -> List[int]:
    """Sandbox instances that run one specific bottle.

    `flatpak kill <app>` stops **every** instance of the sandbox app, i.e.
    killing one container would also kill the games running in the others.
    Each instance carries its own WINEPREFIX, so they can be told apart.
    """
    if not prefix:
        return []
    wanted = {str(prefix), os.path.realpath(prefix)}
    found: List[int] = []
    for pid in running_instances(app_id):
        for candidate in wanted:
            if candidate and _carries_prefix(pid, candidate):
                found.append(pid)
                break
    return found


_APPS_CACHE: Dict[str, Optional[bool]] = {}


def flatpak_installed() -> bool:
    """Is flatpak itself available? (The runtime being built is separate.)"""
    return _flatpak() is not None


def build_script_path() -> Optional[Path]:
    """The script that builds the sandbox runtime, shipped with WinBridge.

    Source trees keep it in ``packaging/``; the .deb installs the same file
    under ``/usr/lib/winbridge/packaging/``.
    """
    project_root = Path(__file__).resolve().parent.parent.parent
    candidate = project_root / "packaging" / "build-sandbox-runtime.sh"
    return candidate if candidate.is_file() else None


def build_runtime(progress_callback=None, cancel_event=None) -> tuple:
    """Build and install the sandbox runtime, reporting its output.

    Takes a minute or two (flatpak build-export plus extension installs), so
    callers must run it off the GUI thread. Returns ``(ok, message)``.
    """
    script = build_script_path()
    if script is None:
        return False, ("未找到 packaging/build-sandbox-runtime.sh"
                       "（源码目录下为 packaging/build-sandbox-runtime.sh）")
    if not flatpak_installed():
        return False, "未安装 flatpak，无法构建沙箱运行时"

    def report(message: str):
        if progress_callback:
            progress_callback(message)

    report("正在构建 flatpak 沙箱运行时…")
    process = None
    lines: List[str] = []
    try:
        process = subprocess.Popen(
            ["bash", str(script)], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, bufsize=1)
        assert process.stdout is not None
        for line in process.stdout:
            line = line.strip()
            if line:
                lines.append(line)
                report(line[:120])
            if cancel_event is not None and cancel_event.is_set():
                process.terminate()
                return False, "已取消"
        returncode = process.wait(timeout=60)
    except Exception as error:  # noqa: BLE001 - surfaced to the dialog
        return False, str(error)
    finally:
        if process is not None and process.poll() is None:
            process.kill()

    tail = "\n".join(lines[-6:])
    if returncode != 0:
        return False, (tail or "构建脚本执行失败")[:600]
    return True, tail or "沙箱运行时已安装"


def app_installed(app_id: str = APP_ID) -> bool:
    """Is the sandbox runtime app installed (user or system)?"""
    if app_id in _APPS_CACHE:
        return bool(_APPS_CACHE[app_id])
    flatpak = _flatpak()
    if not flatpak:
        _APPS_CACHE[app_id] = False
        return False
    # `flatpak info` aborts with an assertion for apps installed from a local
    # (non-summary) repo, so ask the app list instead.
    result = _run([flatpak, "list", "--app", "--columns=application"])
    ok = app_id in result.stdout.split()
    _APPS_CACHE[app_id] = ok
    return ok


def forget_app_cache():
    _APPS_CACHE.clear()


def _deploy_roots() -> List[Path]:
    """Directories flatpak deploys runtimes into (system first)."""
    roots = [Path("/var/lib/flatpak"), Path.home() / ".local" / "share" / "flatpak"]
    return [r for r in roots if r.is_dir()]


def extension_files(extension_id: str) -> List[Path]:
    """`files` directory of every deployed extension matching `extension_id`."""
    found: List[Path] = []
    for root in _deploy_roots():
        base = root / "runtime" / extension_id
        if not base.is_dir():
            continue
        for arch_dir in sorted(base.iterdir()):
            if not arch_dir.is_dir():
                continue
            for branch in sorted(arch_dir.iterdir()):
                files = branch / "active" / "files"
                if files.is_dir():
                    found.append(files)
    return found


def wine_root(wine_path: str) -> Optional[Path]:
    """Directory holding a self-contained Wine (bin/ + lib/).

    The sandbox mounts this read-only, so it must not be a system directory:
    bind-mounting `/usr` into a flatpak sandbox would replace the runtime's
    own libc. Wine installed by the distro at /usr/bin/wine resolves through
    its symlink and usually lands in /opt, which is fine.
    """
    real = Path(os.path.realpath(wine_path))
    if real.parent.name == "bin":
        root = real.parent.parent
    else:
        root = real.parent
    if not (root / "lib").is_dir():
        # Not a self-contained install (distro wine: /usr/bin/wine + /usr/lib)
        return None
    if str(root) in ("/usr", "/", "/usr/local") or str(root).startswith("/usr/"):
        return None
    return root


def _wineserver_dir() -> Path:
    """Directory Wine keeps its per-prefix server sockets in.

    Wine names that directory after the uid only (`/tmp/.wine-<uid>`) and
    looks for the existing server there. Every flatpak sandbox gets a private
    /tmp, so without mounting this one directory a second sandbox starts a
    *second* wineserver for the same prefix. That is what hung wine's own
    taskmgr: it ran in a fresh sandbox while another wineserver held the
    prefix. The mount has to exist before flatpak starts, hence the mkdir.
    """
    path = Path("/tmp") / f".wine-{os.getuid()}"
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        pass
    return path


def _socket_alive(path: Path) -> bool:
    """Is a Unix socket still served (the probe Wine itself uses)?"""
    try:
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            return False
    except OSError:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            probe.connect(str(path))
        return True
    except OSError:
        return False


def prune_stale_server_dirs(root: Path = None,
                            min_age: float = STALE_SERVER_AGE) -> List[str]:
    """Drop `/tmp/.wine-<uid>/server-*` dirs whose wineserver is gone.

    A killed sandbox cannot clean up after itself, and a leftover directory
    makes the next sandboxed Wine mis-handle the prefix: winecfg shows up
    for a few seconds and then disappears, or two wineservers end up fighting
    over the same registry (which is what left the tool "没有响应"). A directory
    is stale when it has no socket at all, or its socket refuses connections;
    anything younger than `min_age` is left alone so a server that is still
    starting up keeps its socket.

    Returns the names of the directories removed.
    """
    root = Path(root) if root is not None else _wineserver_dir()
    now = time.time()
    removed: List[str] = []
    try:
        entries = sorted(p for p in root.iterdir()
                         if p.is_dir() and p.name.startswith("server-"))
    except OSError:
        return removed
    for entry in entries:
        try:
            if now - entry.stat().st_mtime < min_age:
                continue
        except OSError:
            continue
        socket_path = entry / "socket"
        if socket_path.exists() and _socket_alive(socket_path):
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            removed.append(entry.name)
    return removed


# Rewritten ICD manifests live in the user data dir: the sandbox mounts $HOME,
# so anything written there is visible inside at the same absolute path.
ICD_DIR = (Path.home() / ".local" / "share" / "winbridge"
           / "sandbox-runtime" / "icd.d")


def rewrite_icd(source: Path, library_root: Path,
                out_dir: Path = None) -> Optional[Path]:
    """Copy one Vulkan ICD manifest with `library_path` pointing at the mount.

    The manifests shipped inside a GL extension name the driver by the path
    flatpak would deploy it to (`/usr/lib/<triplet>/GL/default/lib/…`).
    WinBridge bind-mounts the extension's `files` directory instead, so those
    paths do not exist in the sandbox and the loader drops every driver it
    finds there. Only the 64-bit extension happens to be deployed by the
    runtime itself, which is why 32-bit Wine processes were the ones failing:
    DXVK/VKD3D then abort with "Failed to create Vulkan instance" and the
    game never starts.

    Returns the rewritten manifest, or None when it cannot be produced (the
    caller then falls back to the original file).
    """
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    icd = data.get("ICD")
    if not isinstance(icd, dict):
        return None
    library = Path(str(icd.get("library_path") or ""))
    if not library.name:
        return None
    target = Path(library_root) / "lib" / library.name
    if not target.is_file():
        return None
    icd["library_path"] = str(target)
    text = json.dumps(data, ensure_ascii=False, indent=1,
                      sort_keys=True) + "\n"
    digest = hashlib.sha1(f"{source}\n{text}".encode("utf-8")).hexdigest()[:16]
    out_dir = Path(out_dir) if out_dir is not None else ICD_DIR
    out = out_dir / f"{digest}.json"
    try:
        if out.is_file() and out.read_text(encoding="utf-8") == text:
            return out
        out_dir.mkdir(parents=True, exist_ok=True)
        temp = out.with_name(out.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, out)
    except OSError:
        return None
    return out


def prune_icd_dir(out_dir: Path = None, keep=None) -> int:
    """Delete rewritten manifests that are no longer produced."""
    out_dir = Path(out_dir) if out_dir is not None else ICD_DIR
    keep = {str(Path(p)) for p in (keep or [])}
    removed = 0
    try:
        entries = list(out_dir.glob("*.json"))
    except OSError:
        return 0
    for entry in entries:
        if str(entry) in keep:
            continue
        try:
            entry.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _graphics_env() -> Dict[str, str]:
    """Environment that points Mesa at the sandbox's own drivers."""
    dri_dirs: List[str] = []
    lib_dirs: List[str] = []
    icds: List[str] = []
    for ext in GL_EXTENSIONS:
        for files in extension_files(ext):
            lib = files / "lib"
            if (lib / "dri").is_dir():
                dri_dirs.append(str(lib / "dri"))
            if lib.is_dir():
                lib_dirs.append(str(lib))
            icd_dir = lib / "vulkan" / "icd.d"
            if not icd_dir.is_dir():
                continue
            for source in sorted(icd_dir.glob("*.json")):
                # A manifest the sandbox cannot resolve would silently drop
                # that driver, so fall back to the original only as a last
                # resort (the 64-bit one is deployed by flatpak anyway).
                rewritten = rewrite_icd(source, files)
                icds.append(str(rewritten or source))
    prune_icd_dir(keep=icds)
    env: Dict[str, str] = {}
    if dri_dirs:
        env["LIBGL_DRIVERS_PATH"] = ":".join(dri_dirs)
    if lib_dirs:
        env["LD_LIBRARY_PATH"] = ":".join(lib_dirs)
    if icds:
        env["VK_DRIVER_FILES"] = ":".join(icds)
        env["VK_ICD_FILENAMES"] = env["VK_DRIVER_FILES"]
    return env


class SandboxRuntime:
    """Launches commands inside the WinBridge sandbox flatpak app."""

    def __init__(self, app_id: str = APP_ID):
        self.app_id = app_id

    def available(self) -> bool:
        return app_installed(self.app_id) and bool(_flatpak())

    def _fs_args(self, wine_path: str) -> List[str]:
        args = ["--filesystem=home"]
        # Share the wineserver socket dir, not the whole /tmp: one wineserver
        # per prefix is what keeps a second sandboxed launch from deadlocking
        # on the registry/prefix the first one holds. A dir left behind by a
        # killed sandbox is removed first — see prune_stale_server_dirs().
        server_dir = _wineserver_dir()
        prune_stale_server_dirs(server_dir)
        args.append(f"--filesystem={server_dir}")
        root = wine_root(wine_path)
        if root is not None:
            args.append(f"--filesystem={root}:ro")
        for ext in GL_EXTENSIONS:
            for files in extension_files(ext):
                args.append(f"--filesystem={files}:ro")
        return args

    def visible_wine(self, wine_path: str) -> str:
        """Path of the Wine binary *inside* the sandbox.

        `/usr/bin/wine` is usually a symlink into `/opt/…`, and the sandbox's
        `/usr` is the runtime, not the host: the symlink does not exist there
        even though its target is mounted. Resolve it.
        """
        real = os.path.realpath(wine_path)
        root = wine_root(wine_path)
        if root is not None:
            try:
                if Path(real).is_relative_to(root):
                    return real
            except (OSError, ValueError):
                pass
        return wine_path

    def command(self, argv: List[str], wine_path: str,
                env: Dict[str, str] = None) -> List[str]:
        """Wrap a single executable + arguments."""
        argv = [self.visible_wine(str(argv[0])), *argv[1:]]
        exports = " ".join(f"{k}={shlex.quote(v)}"
                           for k, v in self._env(wine_path, env).items())
        inner = " ".join(shlex.quote(str(a)) for a in argv)
        script = f"export {exports}; exec {inner}" if exports else f"exec {inner}"
        return ["flatpak", "run", *self._fs_args(wine_path),
                f"--command=bash", self.app_id, "-c", script]

    def shell_command(self, command: str, wine_path: str,
                      env: Dict[str, str] = None) -> List[str]:
        """Wrap a shell command string (run_cmd style)."""
        exports = " ".join(f"{k}={shlex.quote(v)}"
                           for k, v in self._env(wine_path, env).items())
        script = f"export {exports}; {command}" if exports else command
        return ["flatpak", "run", *self._fs_args(wine_path),
                "--command=bash", self.app_id, "-c", script]

    def _env(self, wine_path: str, env: Dict[str, str] = None) -> Dict[str, str]:
        merged = _graphics_env()
        if env:
            merged.update({k: str(v) for k, v in env.items() if v is not None})
        merged.setdefault("WINEDEBUG", "-all")
        return merged

    def kill(self, timeout: int = 10, bottle_path: str = None):
        """Terminate this bottle's sandbox session.

        With a prefix, only the instances running it are killed; without one
        (or when none is found) every instance of the sandbox app is stopped
        so a leaked session cannot survive.
        """
        if bottle_path:
            killed = self._kill_instances(
                instance_pids_for_prefix(bottle_path, self.app_id))
            if killed:
                return
        flatpak = _flatpak()
        if not flatpak:
            return
        try:
            subprocess.run([flatpak, "kill", self.app_id],
                           capture_output=True, timeout=timeout)
        except Exception:
            pass

    @staticmethod
    def _kill_instances(pids: List[int]) -> bool:
        """SIGKILL instance wrappers; their PID namespace dies with them."""
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        return bool(pids)


# prefix path -> (mtime, SandboxRuntime or None)
_PREFIX_CACHE: Dict[str, Tuple[float, Optional[SandboxRuntime]]] = {}


def forget_prefix_cache(bottle_path: str):
    """Drop the cached runtime after bottle.json is rewritten."""
    _PREFIX_CACHE.pop(str(bottle_path), None)


def sandbox_for_prefix(bottle_path: str) -> Optional[SandboxRuntime]:
    """Return the runtime configured for a prefix, or None for host mode."""
    meta = Path(bottle_path) / "bottle.json"
    try:
        mtime = meta.stat().st_mtime
    except OSError:
        return None
    cached = _PREFIX_CACHE.get(bottle_path)
    if cached and cached[0] == mtime:
        return cached[1]

    runtime: Optional[SandboxRuntime] = None
    try:
        with open(meta, "r", encoding="utf-8") as f:
            data = json.load(f)
        if (data.get("sandbox") or "host") == "flatpak":
            candidate = SandboxRuntime(data.get("sandbox_app_id") or APP_ID)
            runtime = candidate if candidate.available() else None
    except (OSError, json.JSONDecodeError):
        runtime = None
    _PREFIX_CACHE[bottle_path] = (mtime, runtime)
    return runtime