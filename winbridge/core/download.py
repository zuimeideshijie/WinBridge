"""Component installer using winetricks for Wine components."""

import contextlib
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import ssl
import tarfile
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .config import Config


class InstallCancelled(Exception):
    """Raised when the user cancels a running component install."""


def check_cancel(cancel_event):
    """Abort the current install if the caller's cancel event is set."""
    if cancel_event is not None and cancel_event.is_set():
        raise InstallCancelled()


# GitHub 直连在 CN 网络经常超时（release 资产尤其明显），所有 GitHub
# 资源统一走镜像前缀：镜像的用法是 "<镜像前缀><完整原始 URL>"。
# 前两个是首选镜像（实测速度最好），其余仅作兜底。
# 微软下载源（aka.ms / download.microsoft.com / *.visualstudio.microsoft.com）
# 本身可用，保持直连，不经过镜像。
GITHUB_MIRRORS = (
    "https://gh-proxy.org/",
    "https://v6.gh-proxy.org/",
    "https://gh-proxy.com/",
    "https://ghproxy.net/",
    "https://ghfast.top/",
)

_GITHUB_HOSTS = (
    "github.com",
    "raw.githubusercontent.com",
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
)


def is_github_url(url: str) -> bool:
    """Whether a URL points at GitHub and should go through a mirror."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in _GITHUB_HOSTS or host.endswith(".github.com")


# Microsoft hosts: reachable directly (mirrors only add failure points), but
# their CN CDN nodes sometimes serve an incomplete TLS chain, so they are
# opened without certificate verification.
_MS_DOWNLOAD_HOSTS = (
    "download.microsoft.com",
    "download.visualstudio.microsoft.com",
    "aka.ms",
)

# A single connection from CN to the Microsoft/GitHub CDNs is usually
# throttled far below the available bandwidth. Files above this size are
# fetched as several parallel range requests, which routinely multiplies
# throughput; servers that ignore Range fall back to one stream.
SEGMENT_MIN_SIZE = 4 * 1024 * 1024
MAX_SEGMENTS = 8
_SEGMENT_MIN_PIECE = 1 * 1024 * 1024


def _extract_all(tf: tarfile.TarFile, dest_dir: str):
    """Extract an archive without letting it write outside dest_dir."""
    if hasattr(tarfile, "data_filter"):
        tf.extractall(dest_dir, filter="data")
    else:  # Python < 3.12
        tf.extractall(dest_dir)


def _open_url(url: str, timeout: int, method: str = None,
              headers: dict = None):
    """urlopen wrapper that verifies certificates whenever it can.

    A few Microsoft CDN endpoints ship a chain some system trust stores reject;
    those are retried without verification (the payload is an installer that
    still has to pass its own integrity check) instead of disabling
    verification for every download.
    """
    request_headers = {"User-Agent": "WinBridge/1.3.10"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, headers=request_headers, method=method)
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except (ssl.SSLError, urllib.error.URLError) as error:
        reason = getattr(error, "reason", error)
        if host not in _MS_DOWNLOAD_HOSTS or not isinstance(
                reason, (ssl.SSLError, ssl.CertificateError)):
            raise
        return urllib.request.urlopen(
            request, timeout=timeout,
            context=ssl._create_unverified_context())


# Release tarballs do not agree on how the 32-bit payload directory is named:
# DXVK ships x32/, vkd3d-proton ships x86/. Both must be accepted, otherwise
# the 32-bit DLLs are silently never installed and 32-bit games keep loading
# Wine's builtin translation layer.
BIN_DIR_32 = ("x32", "x86")
BIN_DIR_64 = ("x64", "amd64")

# PE machine types.
_PE_X86 = 0x014C
_PE_X64 = 0x8664


def pe_machine(path) -> Optional[int]:
    """Machine type from a PE file header (0x14c = x86, 0x8664 = x64)."""
    try:
        with open(path, "rb") as f:
            header = f.read(0x40)
            if header[:2] != b"MZ" or len(header) < 0x40:
                return None
            offset = int.from_bytes(header[0x3C:0x40], "little")
            f.seek(offset)
            sig = f.read(6)
            if sig[:4] != b"PE\0\0":
                return None
            return int.from_bytes(sig[4:6], "little")
    except OSError:
        return None


def pe_is_64bit(path) -> Optional[bool]:
    """Whether a PE file is 64-bit (None when the header is unreadable)."""
    machine = pe_machine(path)
    if machine is None:
        return None
    if machine == _PE_X64:
        return True
    if machine == _PE_X86:
        return False
    # ARM64/IA64 are 64-bit in plain terms but not what any of our x64
    # payloads are; report "unknown" so callers keep their safe default.
    return None


# Microsoft VC++ runtime DLLs that have to be overridden to native. Without
# the override Wine keeps loading its builtin copy, so the redistributable
# looks installed while C++ applications still fail. Same list as winetricks'
# vcrun2019/vcrun2022 verbs; the VS2015-2022 runtimes are link-compatible.
_VCRUNTIME_DLLS = (
    "api-ms-win-crt-private-l1-1-0",
    "api-ms-win-crt-conio-l1-1-0",
    "api-ms-win-crt-heap-l1-1-0",
    "api-ms-win-crt-locale-l1-1-0",
    "api-ms-win-crt-math-l1-1-0",
    "api-ms-win-crt-runtime-l1-1-0",
    "api-ms-win-crt-stdio-l1-1-0",
    "api-ms-win-crt-time-l1-1-0",
    "atl140",
    "concrt140",
    "msvcp140",
    "msvcp140_1",
    "msvcp140_2",
    "msvcp140_atomic_wait",
    "msvcp140_codecvt_ids",
    "vcamp140",
    "vccorlib140",
    "vcomp140",
    "vcruntime140",
    # Only shipped on x64; harmless as an override on win32 prefixes.
    "vcruntime140_1",
)

_VCRUNTIME_OVERRIDES = {name: "native,builtin" for name in _VCRUNTIME_DLLS}

# A downloader's speed token; a per-second marker is required so that
# "1.2M objects" (winetricks) is not mistaken for a transfer rate.
_SPEED_RE = re.compile(r"(\d+(?:[,.]\d+)?)\s*([KMGT])(?:[Bb])?\s*/\s*s",
                       re.IGNORECASE)


# Winetricks verb → display info mapping
# Components with a "gitcode" block download their files directly (GitHub
# release assets go through GITHUB_MIRRORS; GitCode/GitHub source clones are
# already mirrored); components without it fall back to winetricks.
COMPONENT_MAP = {
    "vcrun2019": {
        "label": "Visual C++ 2019",
        "description": "Microsoft Visual C++ 2015-2019 Redistributable",
        "verb": "vcrun2019",
        # 官方 VC++ v14 运行时（VS2015-2022 共享同一运行时）。
        # 链接来自微软《最新支持的 Visual C++ 可再发行包下载》页面：
        # https://learn.microsoft.com/zh-cn/cpp/windows/latest-supported-vc-redist
        "redist": {
            "urls": {
                "x86": "https://aka.ms/vc14/vc_redist.x86.exe",
                "x64": "https://aka.ms/vc14/vc_redist.x64.exe",
            },
            "install_args": "/install /quiet /norestart",
            # 0 = ok, 3010/1641 = reboot requested, 1638 = newer version present.
            "success_codes": [0, 3010, 1641, 1638],
            "overrides": _VCRUNTIME_OVERRIDES,
            "verify_dlls": {"msvcp140.dll": ["x86", "x64"],
                            "vcruntime140.dll": ["x86", "x64"]},
        },
    },
    "vcrun2022": {
        "label": "Visual C++ 2022",
        "description": "Microsoft Visual C++ 2022 Redistributable",
        "verb": "vcrun2022",
        # 与 vcrun2019 相同：v14 运行时在 VS2017-2026 间二进制兼容，
        # 官方建议直接使用最新 v14 包。
        "redist": {
            "urls": {
                "x86": "https://aka.ms/vc14/vc_redist.x86.exe",
                "x64": "https://aka.ms/vc14/vc_redist.x64.exe",
            },
            "install_args": "/install /quiet /norestart",
            "success_codes": [0, 3010, 1641, 1638],
            "overrides": _VCRUNTIME_OVERRIDES,
            "verify_dlls": {"msvcp140.dll": ["x86", "x64"],
                            "vcruntime140.dll": ["x86", "x64"]},
        },
    },
    "dotnet48": {
        "label": ".NET Framework 4.8",
        "description": "Microsoft .NET Framework 4.8",
        "verb": "dotnet48",
        # winetricks 必须用 dotnet48 verb：直接跑 ndp48 的 /quiet 安装器
        # 在 Wine 下只会留下一个装不完整的运行时（winetricks 会先移除 mono、
        # 装 dotnet40、切到 win7 模式并以 fusion=b 启动安装器）。
        # fusion=b 与安装耗时较长（含 dotnet40 前置），单独放开这两项。
        "winetricks_env": {"WINEDLLOVERRIDES": "fusion=b;winemenubuilder.exe=d"},
        "winetricks_idle_timeout": 900,
        # 首次安装：微软安装器在 Wine 下跑静默 MSI，通常 10~20 分钟且中途无输出。
        "estimated_minutes": 12,
        # winetricks 会用单连接 curl 从微软拉这两个包（约 123MB），CN 网络下
        # 明显更慢。先用 WinBridge 的多线程分片下载器按官方 URL 下好并校验
        # sha256 放进 winetricks 的缓存目录，winetricks 直接复用、不再自下载。
        "winetricks_files": [
            {
                "cache_dir": "dotnet40",
                "file": "dotNetFx40_Full_x86_x64.exe",
                "url": "https://download.microsoft.com/download/9/5/A/95A9616B-7A37-4AF6-BC36-D6EA96C8DAAE/dotNetFx40_Full_x86_x64.exe",
                "sha256": "65e064258f2e418816b304f646ff9e87af101e4c9552ab064bb74d281c38659f",
            },
            {
                "cache_dir": "dotnet48",
                "file": "ndp48-x86-x64-allos-enu.exe",
                "url": "https://download.visualstudio.microsoft.com/download/pr/7afca223-55d2-470a-8edc-6a1739ae3252/abd170b4b0ec15ad0222a809b761a036/ndp48-x86-x64-allos-enu.exe",
                "sha256": "95889d6de3f2070c07790ad6cf2000d33d9a1bdfc6a381725ab82ab1c314fd53",
            },
        ],
        # winetricks 会把容器切到 win7 再装；装完恢复容器原本的 Windows 版本。
        "restore_winver": True,
    },
    "dxvk": {
        "label": "DXVK",
        "description": "DirectX 9/10/11 to Vulkan translation layer",
        "verb": "dxvk",
        # 官方预编译包（无需 meson 编译，避免 "meson: 未找到命令"）。
        # 链接来自 GitHub releases（v2.7.1 → dxvk-2.7.1.tar.gz）。
        "gitcode": {
            "label": "DXVK",
            "version": "2.7.1",
            "type": "precompiled_tarball",
            "tarball_url": "https://github.com/doitsujin/dxvk/releases/download/v2.7.1/dxvk-2.7.1.tar.gz",
            "tarball_file": "dxvk-2.7.1.tar.gz",
            "sha256": "d85ce7c79f57ecd765aaa1b9e7007cb875e6fde9f6d331df799bce73d513ce87",
            "dlls": ["dxgi", "d3d8", "d3d9", "d3d10core", "d3d11"],
        },
    },
    "vkd3d": {
        "label": "VKD3D",
        "description": "DirectX 12 to Vulkan translation layer",
        "verb": "vkd3d",
        # 与 dxvk 相同：改用预编译包，避免源码编译依赖。
        # vkd3d-proton 只发布 .tar.zst（没有 .tar.gz），需 zstd 解压。
        "gitcode": {
            "label": "VKD3D",
            "version": "2.14.1",
            "type": "precompiled_tarball",
            "tarball_url": "https://github.com/HansKristian-Work/vkd3d-proton/releases/download/v2.14.1/vkd3d-proton-2.14.1.tar.zst",
            "tarball_file": "vkd3d-proton-2.14.1.tar.zst",
            "sha256": "ac70ccfe01d610b51ca67a0a44e4f24f5da29c665facc0c2faf47e0818d23168",
            "dlls": ["d3d12", "d3d12core"],
        },
    },
    "faudio": {
        "label": "FAudio",
        "description": "XAudio/X3DAudio reimplementation",
        "verb": "faudio",
        # 预编译包（Kron4ek 构建），与 winetricks 的 faudio verb 同源。
        # 上游 FAudio 源码仓库没有安装脚本，克隆源码在当前环境下无法安装。
        # 上游 wine_setup_faudio.sh 会把 x64/ 里**所有** dll（xaudio2_7、
        # xactengine3_7、x3daudio1_7 等）连同各自覆盖一起装上；只装
        # FAudio.dll 并不会被任何内置 xaudio2 使用。
        "gitcode": {
            "label": "FAudio",
            "version": "20.07",
            "type": "precompiled_tarball",
            "tarball_url": "https://github.com/Kron4ek/FAudio-Builds/releases/download/20.07/faudio-20.07.tar.xz",
            "tarball_file": "faudio-20.07.tar.xz",
            "sha256": "0b8a829b2450647cbc711ca8d0343e6f83cf5d87c5b49b1f5ed1d734c5b6278d",
            "all_dlls": True,
        },
    },
    "gdiplus": {
        "label": "GDI+",
        "description": "GDI+ library",
        "verb": "gdiplus",
    },
    "riched20": {
        "label": "RichEdit 2.0",
        "description": "RichEdit control library",
        "verb": "riched20",
    },
    "msxml3": {
        "label": "MSXML 3.0",
        "description": "Microsoft XML Core Services 3.0",
        "verb": "msxml3",
        # Wine 11 的 msiexec 对这个 2005 年的 msi 会返回 84（读取 summary
        # information 出错）而 winetricks 因此判定失败、跳过后续 64 位步骤；
        # 但 32 位 dll 是 .NET 4.x 安装器必需的（32 位安装器加载
        # system32→syswow64 的 msxml3）。装完直接从 msi 里取出 32 位
        # msxml3.dll/msxml3r.dll 落到 syswow64，并以此判定成功。
        # 预置的 components/winetricks/msxml3/msxml3.msi 曾被截断
        # （651KB vs 官方 1070592 字节），校验后不再使用。
        "msi_assets": {
            "url": "https://media.codeweavers.com/pub/other/msxml3.msi",
            "sha256": "f9c678f8217e9d4f9647e8a1f6d89a7c26a57b9e9e00d39f7487493dd7b4e36c",
            "cache_dir": "msxml3",
            "file": "msxml3.msi",
            "assets": {"msxml3.dll": ["x86"], "msxml3r.dll": ["x86"]},
        },
    },
    "msxml6": {
        "label": "MSXML 6.0",
        "description": "Microsoft XML Core Services 6.0",
        "verb": "msxml6",
        # 官方 Microsoft XML Core Services 6.0 SP2 安全更新 (KB2758696) x64。
        # 链接来自微软下载中心：
        # https://www.microsoft.com/zh-cn/download/details.aspx?id=36303
        "redist": {
            "urls": {
                "x64": "https://download.microsoft.com/download/4/2/e/42e42688-5463-4df9-a843-bf3f0ce16418/msxml6-KB2758696-chs-amd64.exe",
            },
            "install_args": "/quiet /norestart",
            # KB2758696 是自解压 CAB，在 wine 下静默安装会失败；
            # 用 cabextract 提取 msxml6.dll 复制到容器（winetricks 同款做法）。
            "extract_msi": True,
            # 复制了原生 dll 但没写覆盖时 Wine 仍加载内置 msxml6，
            # 表现为「装完没反应」——winetricks 同样显式覆盖。
            # msxml6r.dll 是 msxml6 的资源库，一并覆盖以保持二进制配套。
            "overrides": {"msxml6": "native,builtin",
                          "msxml6r": "native,builtin"},
        },
    },
    "corefonts": {
        "label": "Core Fonts",
        "description": "Microsoft core web fonts (Arial, Times, etc.)",
        "verb": "corefonts",
        # cabextract + a handful of reg calls; the cabs come from SourceForge.
        "winetricks_idle_timeout": 900,
    },
    "cjkfonts": {
        "label": "CJK Fonts",
        "description": ("Chinese/Japanese/Korean fonts (Source Han Sans + "
                        "Unifont, aliased to SimSun/YaHei etc.)"),
        "verb": "cjkfonts",
        # winetricks registers every font face through
        # C:\windows\syswow64\regedit.exe, so the prefix really does need its
        # 32-bit half (about 80 such calls per run).
        # ~80 sequential `wine regedit` calls with WINEDEBUG=-all and no output.
        "winetricks_idle_timeout": 1800,
        "estimated_minutes": 6,
        # winetricks would fetch these with a single curl connection from
        # GitHub (20 MB+), which often stalls on CN networks and then trips the
        # idle timeout. Fetch them here through the mirror chain + segmented
        # downloader and let winetricks reuse its cache.
        "winetricks_files": [
            {
                "cache_dir": "sourcehansans",
                "file": "SourceHanSans.ttc.zip",
                "url": ("https://github.com/adobe-fonts/source-han-sans/"
                        "releases/download/2.004R/SourceHanSans.ttc.zip"),
                "sha256": ("71762913042867bb1536b15e28f44e70cbb1e698eb14"
                           "157ca0a63e8ef34ecb67"),
            },
            {
                "cache_dir": "unifont",
                "file": "unifont-13.0.06.ttf",
                "url": ("https://unifoundry.com/pub/unifont/unifont-13.0.06/"
                        "font-builds/unifont-13.0.06.ttf"),
                "sha256": ("d73c0425811ffd366b0d1973e9338bac26fe7cf08576"
                           "0a12e10c61241915e742"),
            },
        ],
    },
    "allfonts": {
        "label": "All Fonts",
        "description": "All common Windows fonts",
        "verb": "allfonts",
        "direct": True,
        "needs_32bit": False,
    },
    "directmusic": {
        "label": "DirectMusic",
        "description": "DirectMusic API",
        "verb": "directmusic",
        # 其依赖的 dmusic32.dll 仅存在于已从微软删除的 apr2006 redist，
        # 当前网络无法获取，排除出"下载基础文件"默认列表以免拖累整体安装。
        "skip_in_base": True,
        "gitcode": {
            "label": "DirectMusic",
            "version": "Jun2010",
            "type": "directx_redist",
            "sha256": "053f76dcbb28802e23341b6a787e3b0791c0fa5c8d4d011b1044172dbf89c73b",
            "redist_file": "DirectX_Jun2010_redist.exe",
            "redist_url": "https://download.microsoft.com/download/8/4/A/84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/DirectX_Jun2010_redist.exe",
            "dlls": {"dmusic32.dll": ["x86"]},
        },
    },
    "d3dx9": {
        "label": "DirectX 9",
        "description": "DirectX 9 runtime libraries",
        "verb": "d3dx9",
        "gitcode": {
            "label": "DirectX 9",
            "version": "Jun2010",
            "type": "directx_redist",
            "sha256": "053f76dcbb28802e23341b6a787e3b0791c0fa5c8d4d011b1044172dbf89c73b",
            "redist_file": "directx_Jun2010_redist.exe",
            "redist_url": "https://download.microsoft.com/download/8/4/A/84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe",
            "dlls": {
                "d3dx9_43.dll": ["x86", "amd64"],
                "d3dx9_42.dll": ["x86", "amd64"],
                "d3dx9_41.dll": ["x86", "amd64"],
                "d3dx9_40.dll": ["x86", "amd64"],
                "d3dx9_39.dll": ["x86", "amd64"],
                "d3dx9_38.dll": ["x86", "amd64"],
            },
        },
    },
    "d3dx11_43": {
        "label": "DirectX 11",
        "description": "DirectX 11 runtime libraries",
        "verb": "d3dx11_43",
        "gitcode": {
            "label": "DirectX 11",
            "version": "Jun2010",
            "type": "directx_redist",
            "sha256": "053f76dcbb28802e23341b6a787e3b0791c0fa5c8d4d011b1044172dbf89c73b",
            "redist_file": "directx_Jun2010_redist.exe",
            "redist_url": "https://download.microsoft.com/download/8/4/A/84A35BF1-DAFE-4AE8-82AF-AD2AE20B6B14/directx_Jun2010_redist.exe",
            "dlls": {
                "d3dx11_43.dll": ["x86", "amd64"],
                "d3dx11_42.dll": ["x86", "amd64"],
            },
        },
    },
}


class ComponentManager:
    """Installs Wine components via winetricks."""

    def __init__(self, config: Config = None):
        self.config = config or Config()
        self._winetricks_path = self._find_winetricks()
        # Mirror prefix that last worked for a GitHub download (None = direct)
        self._github_mirror = None

    def _preset_dirs(self) -> list:
        """Component directories holding pre-downloaded winetricks payloads.

        Both the current "winetricks" and the legacy "winetricks-cache" names
        are accepted (see ``Config.PRESET_DIR_NAMES``); an old tree otherwise
        looks like it has no presets at all.
        """
        names = getattr(self.config, "PRESET_DIR_NAMES",
                        Config.PRESET_DIR_NAMES)
        roots = []
        for name in names:
            candidate = Path(self.config.components_dir) / name
            if candidate.is_dir():
                roots.append(candidate)
        return roots

    def _payload_dirs(self) -> list:
        """Every directory a payload may already sit in (presets + cache)."""
        roots = list(self._preset_dirs())
        cache = Path(self.config.cache_dir) / "winetricks"
        if cache.is_dir() and cache not in roots:
            roots.append(cache)
        return roots

    def _wine_for_bottle(self, bottle_path: str):
        """The Wine binary this bottle is actually configured to use.

        A bottle may point at a downloaded runner (Wine 11/Soda/Proton), while
        ``config.wine_path`` is only the system/default fallback. Component
        installs must use the bottle's Wine so registry writes and winetricks
        target the same prefix build; otherwise they fail outright once the
        system Wine is removed.
        """
        from .wine import Wine

        selected = ""
        try:
            meta = json.loads(
                (Path(bottle_path) / "bottle.json").read_text("utf-8"))
            selected = meta.get("wine_path") or ""
        except (OSError, ValueError):
            selected = ""

        candidates = [selected, self.config.wine_path]
        for candidate in candidates:
            if candidate and Path(candidate).exists():
                return Wine(candidate)
        return Wine(selected or self.config.wine_path or "wine")

    def _find_winetricks(self) -> str:
        """Find the winetricks binary on the system."""
        # Resolve the project-integrated winetricks path (full clone, metadata/ shipped)
        project_root = Path(__file__).resolve().parent.parent.parent
        project_wt = project_root / "winetricks" / "src" / "winetricks"
        # Check common locations
        candidates = [
            # Project-integrated full winetricks (ships metadata/fonts/*.vars)
            str(project_wt),
            # System winetricks as fallback
            "/usr/bin/winetricks",
            "/usr/local/bin/winetricks",
            "winetricks",
            # Legacy bundled path (kept for older installs)
            str(project_root / "winetricks" / "winetricks"),
            # Lutris bundled winetricks
            str(Path.home() / ".local/share/lutris/runtime/winetricks/winetricks"),
        ]
        for cmd in candidates:
            try:
                result = subprocess.run(
                    ["which", cmd] if cmd == "winetricks" else [cmd, "--version"],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=5
                )
                if result.returncode == 0:
                    return cmd
            except Exception:
                continue
        return "winetricks"

    @property
    def is_available(self) -> bool:
        """Check if winetricks is installed."""
        try:
            result = subprocess.run(
                [self._winetricks_path, "--version"],
                capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=5
            )
            return result.returncode == 0
        except Exception:
            return False

    # Wine aborts a 32-bit process it cannot load with this pair of lines;
    # on its own it looks like a broken component, not like a missing
    # half of the Wine installation.
    _32BIT_ERROR = re.compile(r"c0000135|syswow64.{0,4}ntdll", re.I)
    # A client that lost its wineserver prints one line and exits; the install
    # then looks like a plain failure with no reason attached.
    _SESSION_ERROR = re.compile(
        r"wine client error|recvmsg|wineserver.*(?:died|crash)", re.I)

    def _32bit_blocker(self, bottle_path: str) -> str:
        """Why 32-bit installers cannot run in this bottle ("" when fine).

        Debian and Ubuntu split Wine into `wine64` and `wine32:i386`. A
        machine that only has the first half still creates win64 prefixes
        that work for 64-bit programs, but every 32-bit payload — .NET 4.8,
        the VC++ installers, most DirectX files — aborts inside syswow64.
        """
        wine = self._wine_for_bottle(bottle_path)
        if self._bottle_arch(bottle_path) == "win32":
            return ""
        if not wine.supports_32bit():
            return (
                "该 Wine 缺少 32 位（i386）支持：容器里的 syswow64 加载不了，"
                "所有 32 位安装程序都会以 error c0000135 失败。\n\n"
                "Debian/Ubuntu 补齐即可：\n"
                "    sudo dpkg --add-architecture i386\n"
                "    sudo apt update\n"
                "    sudo apt install -y wine32:i386\n"
                "或在「工具 → Wine 版本管理」下载自带 32 位的运行时"
                "（Wine 11 / Soda / Proton 11）。")
        # winetricks writes the registry through BOTH C:\windows\regedit.exe
        # and C:\windows\syswow64\regedit.exe on a win64 prefix; a prefix
        # created before wine32 existed has an almost empty syswow64, so those
        # calls die and the only clue left is a bare `recvmsg` line.
        if wine.prefix_32bit_state(bottle_path) == "broken_prefix":
            return (
                "这个容器的前缀缺 32 位半边：syswow64 里只有几个系统文件，"
                "而 winetricks 每一步都要调用 C:\\windows\\syswow64\\regedit.exe"
                "（字体、运行库、.NET 都是如此），安装会中途断掉并留下 "
                "wine client error / recvmsg。\n\n"
                "到容器「组件」页点「修复 32 位半边」重建这批文件后重试；"
                "修不好就直接新建一个容器（现在 Wine 已带 32 位组件，"
                "新前缀会一次建全）。")
        return ""

    def _explain_32bit(self, bottle_path: str, log: str) -> str:
        """Put the actionable reason in front of a raw c0000135 log."""
        if not log or not self._32BIT_ERROR.search(log):
            return log
        blocker = self._32bit_blocker(bottle_path)
        if not blocker:
            return log
        return f"{blocker}\n\n原始输出：\n{log}"

    @staticmethod
    def base_components() -> List[str]:
        """Components worth fetching on first run (unavailable ones excluded)."""
        return [name for name, info in COMPONENT_MAP.items()
                if not info.get("skip_in_base")]

    def _prefetch_targets(self, component_name: str,
                          info: dict) -> List[tuple]:
        """(url, local path) pairs; empty when winetricks owns the URLs."""
        cache_dir = self.config.cache_dir / component_name
        targets: List[tuple] = []
        if info.get("redist"):
            for url in info["redist"].get("urls", {}).values():
                if url:
                    targets.append((url, str(cache_dir / Path(url).name)))
            return targets
        gc = info.get("gitcode") or {}
        if gc.get("type") == "precompiled_tarball":
            url = gc.get("tarball_url", "")
            name = gc.get("tarball_file") or (Path(url).name if url else "")
            if url and name:
                targets.append((url, str(cache_dir / name)))
        elif gc.get("type") == "directx_redist":
            url = gc.get("redist_url", "")
            name = gc.get("redist_file") or (Path(url).name if url else "")
            if url and name:
                targets.append((url, str(cache_dir / name)))
        # winetricks pulls .NET / font payloads itself; downloading them here
        # is what makes "只下载" cover the slowest components as well.
        for entry in info.get("winetricks_files") or []:
            targets.append((entry["url"],
                            str(self.config.cache_dir / "winetricks"
                                / entry["cache_dir"] / entry["file"])))
        return targets

    def prefetch(self, component_name: str,
                 progress_callback: Callable = None,
                 cancel_event=None) -> tuple:
        """Download a component's files into the cache, touching no prefix.

        Ticking "下载基础组件" on first run used to install everything into
        whichever bottle happened to be selected — which required a bottle to
        exist at all, and silently picked the wrong one otherwise. Fetching the
        archives is what first run can actually do on its own; installing stays
        a per-bottle decision made on the components page.

        Returns ``(ok, message)``.
        """
        info = COMPONENT_MAP.get(component_name)
        if not info:
            return False, f"未知组件 {component_name}"
        label = info.get("label", component_name)

        if info.get("direct"):
            return True, f"{label} 用本地预置字体，无需下载"

        targets = self._prefetch_targets(component_name, info)
        if not targets:
            # winetricks keeps its own URL list; running it would install,
            # so there is nothing to do here beyond saying so.
            return True, f"{label} 的文件由 winetricks 在安装时下载"

        gc = info.get("gitcode") or {}
        pinned = (gc.get("sha256") or "").lower()

        cached = 0
        for index, (url, local_path) in enumerate(targets):
            if cancel_event is not None and cancel_event.is_set():
                return False, "已取消"
            if Path(local_path).exists():
                valid, _message = self._verify_file(local_path)
                if valid and self._pinned_ok(local_path, pinned):
                    cached += 1
                    continue
                try:
                    os.remove(local_path)
                except OSError:
                    pass
            if progress_callback:
                progress_callback(int(index * 100 / len(targets)), 100,
                                  f"正在下载 {label}...")
            ok, error = self._download_and_verify(
                url, local_path, progress_callback, label,
                cancel_event=cancel_event)
            if not ok:
                return False, f"{label}: {error}"
            if not self._pinned_ok(local_path, pinned):
                with contextlib.suppress(OSError):
                    os.remove(local_path)
                return False, (f"{label} 的校验值与发布页不符，已丢弃"
                               "（镜像可能被篡改，请换网络重试）")

        total = len(targets)
        if cached == total:
            return True, f"{label} 已在缓存（{total} 个文件）"
        return True, f"{label} 下载完成（{total - cached}/{total} 个新文件）"

    def install(self, component_name: str, bottle_path: str,
                progress_callback: Callable = None,
                cancel_event=None) -> tuple:
        """Install a component.

        Returns (success, log, overrides, files): `log` carries the real error
        output when installation fails, `overrides` the DLL overrides that
        were applied and `files` the DLLs placed under drive_c/windows (both
        mirrored into bottle.json so uninstall can revert them).

        `cancel_event` is a threading.Event set by the UI's cancel button.
        Cancelling aborts a running download (partial .part removed), stops
        winetricks, and returns (False, "已取消", {}, []) without touching
        the bottle metadata.
        """
        info = COMPONENT_MAP.get(component_name)
        if not info:
            return False, f"未知组件 '{component_name}'", {}, []

        # Heavy Microsoft installers (.NET 4.8 and friends) spend 10+ minutes
        # inside one silent MSI under Wine with no output of their own. A
        # plain "处理中 …" line then reads like a hang, so stamp every message
        # with elapsed time and say up front how long it normally takes.
        if progress_callback and info.get("estimated_minutes"):
            started = time.monotonic()
            user_callback = progress_callback

            def progress_callback(pct, total, msg, _cb=user_callback,
                                  _t0=started):
                elapsed = int(time.monotonic() - _t0)
                _cb(pct, total, f"[{elapsed // 60}:{elapsed % 60:02d}] {msg}")

        # Sandboxed bottles run Wine inside the flatpak runtime, which has no
        # cabextract/7z/winetricks toolchain; installing here would also spawn
        # a second wineserver for the same prefix. Ask for host mode instead.
        try:
            from .sandbox import sandbox_for_prefix
            if sandbox_for_prefix(str(bottle_path)) is not None:
                return (False,
                        "该容器运行在 flatpak 沙箱中，无法安装组件。\n"
                        "请先在容器「运行环境」里切换为「宿主机」再安装，"
                        "装完可以切回沙箱。", {}, [])
        except Exception:
            pass

        # Only the paths that *run* a Windows installer need 32-bit Wine;
        # DXVK/VKD3D/FAudio just copy files, so they are not blocked here.
        install_type = (info.get("gitcode") or {}).get("type")
        needs_32bit = info.get("needs_32bit")
        if needs_32bit is None:
            needs_32bit = not (info.get("direct")
                               or install_type in ("precompiled_tarball",
                                                   "directx_redist"))
        runs_installer = bool(needs_32bit)
        if runs_installer:
            blocker = self._32bit_blocker(bottle_path)
            if blocker:
                if progress_callback:
                    progress_callback(0, 100, "该 Wine 缺少 32 位支持")
                return False, blocker, {}, []

        try:
            # Custom direct install (bypasses winetricks entirely)
            if info.get("direct"):
                return self._explain_result(
                    bottle_path,
                    self._install_direct(component_name, info, bottle_path,
                                         progress_callback, cancel_event))

            # Microsoft packages (VC++ redistributables, MSXML security updates)
            if "redist" in info:
                return self._explain_result(
                    bottle_path,
                    self._install_redist_exe(component_name, info, bottle_path,
                                             progress_callback, cancel_event))

            # Release assets downloaded through GITHUB_MIRRORS
            if "gitcode" in info:
                install_type = info["gitcode"].get("type", "")
                if install_type == "directx_redist":
                    return self._explain_result(
                        bottle_path,
                        self._install_directx_redist(
                            component_name, info, bottle_path, progress_callback,
                            cancel_event))
                if install_type == "precompiled_tarball":
                    return self._install_precompiled_tarball(
                        component_name, info, bottle_path, progress_callback,
                        cancel_event)
                return False, f"不支持的组件安装类型 '{install_type}'", {}, []

            # Fallback to winetricks for other components
            return self._explain_result(
                bottle_path,
                self._install_via_winetricks(component_name, info, bottle_path,
                                             progress_callback, cancel_event))
        except InstallCancelled:
            if progress_callback:
                progress_callback(0, 100, f"{info['label']} 已取消")
            return False, "已取消", {}, []
        except Exception as error:  # noqa: BLE001 - the UI thread must survive
            # Each branch has its own handling, but a failure before it starts
            # (mkdir on a full disk, a permission error) used to propagate all
            # the way into the Qt thread.
            if progress_callback:
                progress_callback(0, 100, f"{info['label']} 安装失败")
            return False, f"{info['label']}: {error}", {}, []

    def _explain_result(self, bottle_path: str, result: tuple) -> tuple:
        """Same (ok, log, overrides, files), with the reason in front."""
        ok, log, overrides, files = result
        if ok or not log:
            return result
        if log.startswith("安装超时"):
            # Already explained; the recvmsg lines after our own kill would
            # otherwise be blamed on a broken session.
            return result

        hints = []
        if self._32BIT_ERROR.search(log):
            blocker = self._32bit_blocker(bottle_path)
            if blocker:
                hints.append(blocker)
        if self._SESSION_ERROR.search(log):
            hints.append(self._session_hint(bottle_path))

        if not hints:
            return result
        return (False, "\n\n".join(hints) + "\n\n原始输出：\n" + log,
                overrides, files)

    def _session_hint(self, bottle_path: str) -> str:
        """Explain `wine client error … recvmsg` in terms of this bottle."""
        state = self._wine_for_bottle(bottle_path).prefix_32bit_state(
            bottle_path)
        hint = ("Wine 会话在安装过程中断开了（日志里的 wine client error / "
                "recvmsg 就是它），安装因此半途而废。常见原因：同一容器同时有"
                "别的 Wine 会话在跑，或这个前缀的 32 位半边残缺。")
        if state == "broken_prefix":
            return (hint + "\n这个前缀的 syswow64 确实残缺：到容器「组件」页点"
                    "「修复 32 位半边」，修好后再重新安装。")
        if state == "no_wine32":
            return (hint + "\n这个 Wine 不带 32 位组件：先点「补齐 32 位支持」"
                    "（安装 wine32:i386）再重试。")
        prefix = shlex.quote(str(bottle_path))
        return (hint + "\n先结束容器会话并确认 wineserver 已退出，可在终端执行：\n"
                f"WINEPREFIX={prefix} wineserver -k\n"
                "再确认没有 wine 进程。\n如果日志里只有这一行 recvmsg，"
                "多半是安装器自己中途退出，请把上面的「完整日志」路径里的内容发我。")

    def uninstall(self, component_name: str, bottle_path: str,
                  files: List[str] = None, overrides: dict = None,
                  keep_overrides=None,
                  progress_callback: Callable = None) -> tuple:
        """Revert the files and DLL overrides a component installed.

        Same semantics as Bottles' DLLComponent.uninstall(): a <dll>.bck
        backup wins (it is the file the component replaced), otherwise the
        DLL we placed is removed so Wine loads the runner's builtin again.
        The override values are deleted, not just left behind — otherwise
        "卸载" would keep the native DLL in use.

        `files` are paths relative to drive_c/windows; `keep_overrides` are
        DLL names that another installed component still needs.

        Returns (success: bool, log: str).
        """
        files = list(files or [])
        overrides = dict(overrides or {})
        keep = {self._dll_override_name(name) for name in (keep_overrides or [])}

        if progress_callback:
            progress_callback(0, 100, "正在还原组件文件...")

        windows = Path(bottle_path) / "drive_c" / "windows"
        restored, removed, problems = 0, 0, []
        for rel_path in files:
            rel_path = str(rel_path or "")
            if not rel_path or Path(rel_path).is_absolute():
                problems.append(f"跳过可疑记录: {rel_path}")
                continue
            target = windows / rel_path
            backup = target.with_name(target.name + ".bck")
            try:
                if backup.exists():
                    os.replace(str(backup), str(target))
                    restored += 1
                elif target.exists():
                    os.remove(str(target))
                    removed += 1
            except OSError as e:
                problems.append(f"{rel_path}: {e}")

        drop = [name for name in overrides
                if self._dll_override_name(name) not in keep]
        if drop:
            if progress_callback:
                progress_callback(60, 100, "正在移除 DLL 覆盖...")
            ok, err = self._delete_dll_overrides(bottle_path, drop,
                                                 progress_callback)
            if not ok:
                problems.append(err)

        if progress_callback:
            progress_callback(100, 100, f"{component_name} 已卸载")

        if problems:
            return False, "\n".join(problems)
        return True, ""

    def _delete_dll_overrides(self, bottle_path: str, names,
                              progress_callback: Callable = None) -> tuple:
        """Remove HKCU DllOverrides values and verify they are gone."""
        wanted = {self._dll_override_name(name): "-" for name in names}
        if not wanted:
            return True, ""
        try:
            wine = self._wine_for_bottle(bottle_path)
        except Exception as e:
            return False, f"无法移除 DLL 覆盖: {e}"

        last_err = self._import_dll_overrides(wine, bottle_path, wanted)
        applied = self._read_dll_overrides(wine, bottle_path)
        remaining = [name for name in wanted if name in applied]
        if not remaining:
            return True, ""

        for name in remaining:
            try:
                result = wine.run_cmd(
                    bottle_path,
                    f'reg delete "HKCU\\Software\\Wine\\DllOverrides" '
                    f'/v "{name}" /f',
                    timeout=60)
            except Exception as e:
                last_err = str(e)
                continue
            if result.returncode != 0:
                last_err = (result.stdout + result.stderr).strip()[:200]

        applied = self._read_dll_overrides(wine, bottle_path)
        remaining = [name for name in wanted if name in applied]
        if remaining:
            return False, (f"DLL 覆盖移除失败（{', '.join(sorted(remaining))}）："
                           f"{last_err or '注册表仍能读到该值'}")
        return True, ""

    def _suspend_app_overrides(self, bottle_path: str) -> dict:
        """Temporarily drop the app-wide ('*') DLL overrides.

        `*msxml3=native` style values are aimed at the user's programs, but a
        Microsoft installer is a program too: with an incompatible native
        msxml3/gdiplus loaded, the .NET 4.0 setup dies with 0xe06d7363
        (reproduced on a clean prefix: no overrides → rc=0, with them → rc=99).
        They are removed for the duration of the install and put back after.

        Returns the removed overrides so the caller can restore them.
        """
        try:
            applied = self._read_dll_overrides(
                self._wine_for_bottle(bottle_path), bottle_path)
        except Exception:
            return {}
        suspended = {name: mode for name, mode in applied.items()
                     if name.startswith("*")}
        if suspended:
            self._delete_dll_overrides(bottle_path, list(suspended))
        return suspended

    def _restore_dll_overrides(self, bottle_path: str, overrides: dict):
        """Put back overrides removed by _suspend_app_overrides."""
        if overrides:
            self._set_dll_overrides(bottle_path, overrides)

    @contextlib.contextmanager
    def _suspended_app_overrides(self, bottle_path: str):
        """Run a block with the app-wide overrides removed and restored."""
        suspended = self._suspend_app_overrides(bottle_path)
        try:
            yield suspended
        finally:
            self._restore_dll_overrides(bottle_path, suspended)

    # ---- bottle layout / DLL placement helpers -------------------------

    def _bottle_arch(self, bottle_path: str) -> str:
        """'win32' or 'win64' for a prefix (win64 when it cannot be read)."""
        try:
            arch = self._wine_for_bottle(bottle_path).get_prefix_arch(
                bottle_path)
            return arch if arch in ("win32", "win64") else "win64"
        except Exception:
            return "win64"

    def _system_dirs(self, bottle_path: str,
                     arch: str = None) -> Dict[str, Optional[Path]]:
        """Target directories by payload arch.

        A win64 prefix keeps 32-bit DLLs in syswow64 and 64-bit ones in
        system32; a win32 prefix only has system32.
        """
        arch = arch or self._bottle_arch(bottle_path)
        win = Path(bottle_path) / "drive_c" / "windows"
        if arch == "win64":
            return {"x86": win / "syswow64", "x64": win / "system32"}
        return {"x86": win / "system32", "x64": None}

    @staticmethod
    def _dll_override_name(name: str) -> str:
        """Registry value name for a DLL override ('d3d9.dll' → 'd3d9')."""
        name = name.strip().lower()
        return name[:-4] if name.endswith(".dll") else name

    @staticmethod
    def _windows_relative(bottle_path: str, target: Path) -> str:
        """Path of a file inside drive_c/windows (stored in bottle.json)."""
        try:
            return str(Path(target).relative_to(
                Path(bottle_path) / "drive_c" / "windows"))
        except ValueError:
            # Returning the absolute path used to make `windows / rel_path`
            # collapse to that absolute path, so uninstall could delete a file
            # anywhere on the system. Skip the record instead.
            return ""

    @staticmethod
    def _install_dll_file(source: Path, target: Path) -> bool:
        """Copy a DLL into the prefix atomically, backing up what it replaces.

        <dll>.bck keeps the previous file so uninstall can restore it instead
        of losing a user's own DLL, and the temp-file + os.replace dance means
        a failed copy never leaves a truncated DLL behind for Wine to load.
        """
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = target.with_name(target.name + ".bck")
            if target.exists() and not backup.exists():
                shutil.copy2(str(target), str(backup))
            fd, temp_path = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
            os.close(fd)
            try:
                shutil.copy2(str(source), temp_path)
                os.replace(temp_path, str(target))
            except OSError:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(temp_path)
                raise
            return True
        except OSError:
            return False

    @staticmethod
    def _find_bin_dir(root: Path, names) -> Optional[Path]:
        for name in names:
            candidate = Path(root) / name
            if candidate.is_dir():
                return candidate
        return None

    @classmethod
    def _locate_package_root(cls, root: Path) -> Path:
        """Directory of an extracted tarball that holds x32/x64 (or x86/x64)."""
        root = Path(root)
        if cls._find_bin_dir(root, BIN_DIR_32 + BIN_DIR_64):
            return root
        children = sorted(p for p in root.iterdir() if p.is_dir())
        for child in children:
            if cls._find_bin_dir(child, BIN_DIR_32 + BIN_DIR_64):
                return child
        return children[0] if children else root

    @staticmethod
    def _terminate_process_group(process, timeout: float = 5.0):
        """Kill the installer with everything it started.

        winetricks is a bash script; the msiexec, wine and wineserver processes
        it launches share its session. Killing only the script leaves them
        writing into the prefix, so retrying right away hits half-written files
        (and a second wineserver).
        """
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except OSError:
            with contextlib.suppress(OSError):
                process.kill()
        try:
            process.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except OSError:
            with contextlib.suppress(OSError):
                process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=timeout)

    @classmethod
    def _run_grouped(cls, cmd, env, timeout: int, **popen_kwargs):
        """`subprocess.run` for installers: a timeout also kills the group.

        A redist .exe starts msiexec and a wineserver of its own; killing only
        the parent leaves them writing into the prefix.
        """
        process = subprocess.Popen(
            cmd, env=env, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs)
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            cls._terminate_process_group(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.communicate(timeout=5)
            raise
        return subprocess.CompletedProcess(cmd, process.returncode, out, err)

    def _read_dll_overrides(self, wine, bottle_path: str) -> Dict[str, str]:
        """Read back HKCU DllOverrides (empty dict when unreadable)."""
        try:
            result = wine.run_cmd(
                bottle_path, 'reg query "HKCU\\Software\\Wine\\DllOverrides"',
                timeout=60)
        except Exception:
            return {}
        overrides = {}
        for line in result.stdout.splitlines():
            match = re.match(r"^\s+(\S+)\s+REG_SZ\s+(\S+)\s*$", line)
            if match:
                overrides[match.group(1).lower()] = match.group(2)
        return overrides

    @staticmethod
    def _parse_speed(line: str) -> str:
        """'  1.2 MB/s' from a downloader line ('' when there is no rate)."""
        match = _SPEED_RE.search(line)
        if not match:
            return ""
        value, unit = match.groups()
        return f"  {value.replace(',', '.')} {unit.upper()}B/s"

    @staticmethod
    def _font_names(bottle_path: str) -> set:
        """File names currently present in drive_c/windows/Fonts."""
        fonts = Path(bottle_path) / "drive_c" / "windows" / "Fonts"
        try:
            return {entry.name for entry in fonts.iterdir()
                    if entry.is_file()}
        except OSError:
            return set()

    def _pinned_ok(self, path, expected: str) -> bool:
        """Hash check for a pinned download (True when nothing is pinned)."""
        expected = (expected or "").lower()
        if not expected:
            return True
        return self._sha256_file(path) == expected

    @staticmethod
    def _override_diff(before: Dict[str, str],
                       after: Dict[str, str]) -> Dict[str, str]:
        """Overrides this install added or changed.

        Reading the whole DllOverrides key back attributed every other
        component's entries to the one being installed, so uninstalling
        corefonts could drop DXVK's dxgi override.
        """
        return {
            name: value for name, value in after.items()
            if before.get(name) != value
        }

    @staticmethod
    def _override_reg_text(overrides: Dict[str, str]) -> str:
        """REGEDIT body for a set of overrides; '-' deletes a value."""
        lines = ["Windows Registry Editor Version 5.00", "",
                 r"[HKEY_CURRENT_USER\Software\Wine\DllOverrides]"]
        for name, mode in overrides.items():
            # "value=-" deletes the value (REGEDIT syntax) — uninstall needs
            # that so Wine really falls back to its builtin DLL.
            lines.append(f'"{name}"=-' if mode in (None, "-")
                         else f'"{name}"="{mode}"')
        return "\r\n".join(lines) + "\r\n"

    def _import_dll_overrides(self, wine, bottle_path: str,
                              overrides: Dict[str, str]) -> str:
        """Write several overrides with a single regedit import.

        Every `wine` invocation starts a wineserver (seconds of overhead), so
        a component with 20+ DLLs would otherwise take a minute just to
        register them. Returns "" on success, an error string otherwise.
        """
        reg_path = None
        try:
            fd, reg_path = tempfile.mkstemp(prefix="winbridge_ov_", suffix=".reg")
            with os.fdopen(fd, "w", encoding="utf-16") as handle:
                handle.write(self._override_reg_text(overrides))
            result = wine.run_cmd(bottle_path, f'regedit /S "{reg_path}"',
                                  timeout=120)
            if result.returncode != 0:
                return (result.stdout + result.stderr).strip()[:200]
            return ""
        except Exception as e:
            return str(e)
        finally:
            if reg_path:
                try:
                    os.remove(reg_path)
                except OSError:
                    pass

    def _set_dll_overrides(self, bottle_path: str, overrides: dict,
                           progress_callback: Callable = None) -> tuple:
        """Write HKCU DllOverrides and verify Wine reads them back.

        A native DLL copied into the prefix is ignored while Wine keeps its
        builtin loaded — that is exactly what "安装成功但没效果" looks like.
        The values are imported in one go and then read back; anything that
        did not land is written individually and reported as an error if it
        still does not stick.

        Returns (success: bool, error: str).
        """
        wanted = {self._dll_override_name(k): v
                  for k, v in (overrides or {}).items()}
        if not wanted:
            return True, ""
        try:
            wine = self._wine_for_bottle(bottle_path)
        except Exception as e:
            return False, f"无法写入 DLL 覆盖: {e}"

        if progress_callback:
            progress_callback(95, 100, "正在注册 DLL 覆盖...")

        last_err = self._import_dll_overrides(wine, bottle_path, wanted)
        applied = self._read_dll_overrides(wine, bottle_path)
        missing = {n: m for n, m in wanted.items() if applied.get(n) != m}
        if not missing:
            return True, ""

        # Import did not take (e.g. regedit unavailable) — try one by one.
        for name, mode in missing.items():
            try:
                result = wine.run_cmd(
                    bottle_path,
                    f'reg add "HKCU\\Software\\Wine\\DllOverrides" '
                    f'/v "{name}" /d "{mode}" /f',
                    timeout=60)
            except Exception as e:
                last_err = str(e)
                continue
            if result.returncode != 0:
                last_err = (result.stdout + result.stderr).strip()[:200]

        applied = self._read_dll_overrides(wine, bottle_path)
        missing = {n: m for n, m in wanted.items() if applied.get(n) != m}
        if not missing:
            return True, ""

        detail = last_err or "注册表读回的覆盖值与预期不一致"
        return False, (
            f"DLL 覆盖写入失败（{', '.join(sorted(missing))}）：{detail}\n"
            f"文件已复制，但 Wine 仍会加载内置 DLL，组件不会生效。")

    def _download_candidates(self, url: str) -> List[tuple]:
        """Ordered (mirror_prefix, url) pairs to try for a download.

        GitHub URLs go through the mirror that worked last time first, then
        the remaining mirrors, and the original GitHub URL as a last resort.
        Anything else (e.g. Microsoft download hosts) is returned untouched
        with a prefix of None.
        """
        if not is_github_url(url):
            return [(None, url)]
        mirrors = list(GITHUB_MIRRORS)
        if self._github_mirror in mirrors:
            mirrors.remove(self._github_mirror)
            mirrors.insert(0, self._github_mirror)
        return [(m, f"{m}{url}") for m in mirrors] + [(None, url)]

    def _download_file(self, url: str, dest_path: str,
                       progress_callback: Callable = None,
                       label: str = "",
                       cancel_event=None) -> tuple:
        """Download a file, routing GitHub URLs through mirrors.

        Each candidate source is tried in turn; the mirror that succeeds is
        remembered so subsequent downloads skip the ones that don't work.
        Returns (success: bool, error: str).
        """
        candidates = self._download_candidates(url)
        last_err = ""
        for prefix, candidate in candidates:
            check_cancel(cancel_event)
            if progress_callback:
                host = urllib.parse.urlsplit(prefix).hostname if prefix else ""
                suffix = f"（镜像 {host}）" if host else ""
                progress_callback(0, 100, f"正在下载 {label}{suffix}...")
            ok, err = self._download_one(candidate, dest_path, progress_callback,
                                         label, mirrored=bool(prefix),
                                         cancel_event=cancel_event)
            if ok:
                self._github_mirror = prefix
                return True, ""
            last_err = err
        if len(candidates) > 1:
            return False, f"下载失败（已尝试 {len(candidates)} 个源）: {last_err}"
        return False, f"下载失败: {last_err}"

    @staticmethod
    def _probe_download(url: str, timeout: int = 30) -> tuple:
        """(size, supports_ranges) for a URL; (0, False) when unknown."""
        try:
            with _open_url(url, min(timeout, 30), method="HEAD") as resp:
                size = int(resp.headers.get("Content-Length") or 0)
                ranges = "bytes" in (
                    resp.headers.get("Accept-Ranges") or "").lower()
                if size and ranges:
                    return size, True
        except Exception:
            pass
        # Some CDNs only advertise range support on a GET
        try:
            with _open_url(url, min(timeout, 30),
                           headers={"Range": "bytes=0-0"}) as resp:
                if getattr(resp, "status", None) == 206:
                    total = resp.headers.get("Content-Range", "").rsplit("/", 1)[-1]
                    if total.isdigit():
                        return int(total), True
        except Exception:
            pass
        return 0, False

    @staticmethod
    def _progress_message(label: str, done: int, total: int,
                          speed: float = 0) -> tuple:
        """(percent, message) with MB/speed/ETA for the download bar."""
        if not total:
            return 50, f"正在下载 {label}  {done / (1024 * 1024):.1f}MB"
        percent = min(int(done * 100 / total), 99)
        message = (f"正在下载 {label}  "
                   f"{done / (1024 * 1024):.1f}/{total / (1024 * 1024):.1f}MB")
        if speed > 0:
            message += f"  {speed / 1024:.1f}KB/s"
            if done < total:
                left = int((total - done) / speed)
                message += f"  剩余 {left // 60}m{left % 60}s"
        return percent, message

    def _download_segmented(self, url: str, dest_path: str, size: int,
                            progress_callback: Callable, label: str,
                            cancel_event) -> bool:
        """Fetch a large file with parallel range requests.

        Returns False when the server or proxy cannot serve ranges — the
        caller then falls back to a single stream, so a mirror lying about
        range support never breaks an install.
        """
        import threading

        segments = min(MAX_SEGMENTS, max(2, size // _SEGMENT_MIN_PIECE))
        piece = size // segments
        ranges = [
            (i * piece, size - 1 if i == segments - 1 else (i + 1) * piece - 1)
            for i in range(segments)
        ]
        part_paths = [f"{dest_path}.seg{i}" for i in range(segments)]
        lock = threading.Lock()
        state = {"done": 0, "error": None, "cancelled": False,
                 "last_report": 0.0, "last_bytes": 0, "last_time": time.time()}

        def report():
            now = time.time()
            with lock:
                done = state["done"]
                elapsed = now - state["last_time"]
                if elapsed <= 0:
                    return
                speed = (done - state["last_bytes"]) / elapsed
                state["last_time"] = now
                state["last_bytes"] = done
                if now - state["last_report"] < 0.2 and done < size:
                    return
                state["last_report"] = now
            if progress_callback:
                percent, message = ComponentManager._progress_message(
                    label, done, size, speed)
                progress_callback(percent, 100, message)

        def worker(index: int, start: int, end: int):
            try:
                with _open_url(url, 60, headers={
                        "Range": f"bytes={start}-{end}"}) as resp:
                    if getattr(resp, "status", None) != 206:
                        raise OSError("服务器不支持分段下载")
                    with open(part_paths[index], "wb") as handle:
                        while True:
                            buf = resp.read(65536)
                            if not buf:
                                break
                            check_cancel(cancel_event)
                            handle.write(buf)
                            with lock:
                                state["done"] += len(buf)
                            report()
            except InstallCancelled:
                with lock:
                    state["cancelled"] = True
            except Exception as exc:  # noqa: BLE001 - fall back below
                with lock:
                    state["error"] = exc

        def cleanup():
            for part in part_paths:
                with contextlib.suppress(OSError):
                    os.remove(part)

        try:
            threads = [threading.Thread(target=worker, args=(i, s, e), daemon=True)
                       for i, (s, e) in enumerate(ranges)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            if state["cancelled"]:
                raise InstallCancelled()
            if state["error"] is not None:
                return False
            received = sum(os.path.getsize(p) for p in part_paths
                           if os.path.exists(p))
            if received != size:
                return False

            temp_path = dest_path + ".part"
            with open(temp_path, "wb") as out:
                for part in part_paths:
                    with open(part, "rb") as src:
                        shutil.copyfileobj(src, out, 1024 * 256)
            os.replace(temp_path, dest_path)
            return True
        except InstallCancelled:
            raise
        except (OSError, RuntimeError):
            return False
        finally:
            cleanup()

    def _download_stream(self, url: str, dest_path: str,
                         progress_callback: Callable, label: str,
                         cancel_event, timeout: int):
        """Single-connection download with resumable .part file."""
        part_path = dest_path + ".part"
        with _open_url(url, timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            last_time = time.time()
            last_bytes = 0

            with open(part_path, "wb") as handle:
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    # Checked per chunk (~64KB) so cancelling a slow download
                    # stops within a fraction of a second.
                    check_cancel(cancel_event)
                    handle.write(buf)
                    downloaded += len(buf)

                    if progress_callback:
                        now = time.time()
                        if now - last_time >= 0.2 or not total:
                            elapsed = now - last_time
                            speed = ((downloaded - last_bytes) / elapsed
                                     if elapsed > 0 else 0)
                            percent, message = ComponentManager._progress_message(
                                label, downloaded, total, speed)
                            progress_callback(percent, 100, message)
                            last_time = now
                            last_bytes = downloaded

            os.replace(part_path, dest_path)

    def _download_one(self, url: str, dest_path: str,
                      progress_callback: Callable = None,
                      label: str = "", mirrored: bool = False,
                      cancel_event=None) -> tuple:
        """Download a single URL with real-time progress and speed reporting.

        Large files are split into parallel range requests (faster from CN);
        everything else streams single-connection. Returns (success, error).
        """
        # Mirrors are either healthy or plainly dead, so don't spend as long
        # on them as on the (usually slower but reliable) official hosts.
        attempts = 2 if mirrored else 3
        timeout = 60 if mirrored else 120

        last_err = None
        for attempt in range(attempts):
            check_cancel(cancel_event)
            part_path = dest_path + ".part"
            try:
                size, ranges = self._probe_download(url, timeout)
                if ranges and size >= SEGMENT_MIN_SIZE:
                    if self._download_segmented(
                            url, dest_path, size, progress_callback, label,
                            cancel_event):
                        if progress_callback:
                            progress_callback(100, 100, f"{label} 下载完成")
                        return True, ""
                self._download_stream(url, dest_path, progress_callback, label,
                                      cancel_event, timeout)
                if progress_callback:
                    progress_callback(100, 100, f"{label} 下载完成")
                return True, ""
            except InstallCancelled:
                with contextlib.suppress(OSError):
                    os.remove(part_path)
                raise
            except Exception as e:
                last_err = e
                with contextlib.suppress(OSError):
                    os.remove(part_path)
                if attempt < attempts - 1:
                    time.sleep(2)
                    continue
        return False, str(last_err)

    @staticmethod
    def _verify_file(filepath: str) -> tuple:
        """Verify the integrity of a downloaded file.

        Checks:
          - File exists and is not empty
          - For archives (.tar.gz/.tar.xz/.zip): verify archive structure
          - For executables (.exe): verify PE header

        Returns (valid: bool, message: str).
        """
        path = Path(filepath)
        if not path.exists():
            return False, "文件不存在"
        if path.stat().st_size == 0:
            return False, "文件为空"

        ext = path.suffix.lower()
        name = path.name.lower()

        # .tar.gz / .tgz
        if name.endswith(".tar.gz") or name.endswith(".tgz"):
            try:
                with tarfile.open(filepath, "r:gz") as tf:
                    members = tf.getmembers()
                    if not members:
                        return False, "压缩包为空"
                return True, ""
            except (tarfile.TarError, EOFError, OSError) as e:
                return False, f"tar.gz 损坏: {e}"

        # .tar.xz
        if name.endswith(".tar.xz"):
            try:
                with tarfile.open(filepath, "r:xz") as tf:
                    members = tf.getmembers()
                    if not members:
                        return False, "压缩包为空"
                return True, ""
            except (tarfile.TarError, EOFError, OSError) as e:
                return False, f"tar.xz 损坏: {e}"

        # .tar.zst / .tzst — tarfile has no zstd support, so verify with the CLI
        if name.endswith(".tar.zst") or name.endswith(".tzst"):
            try:
                result = subprocess.run(["zstd", "-t", filepath],
                                        capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=300)
            except FileNotFoundError:
                # No zstd CLI: fall back to checking the frame magic number
                with open(filepath, "rb") as f:
                    magic = f.read(4)
                if magic != b"\x28\xb5\x2f\xfd":
                    return False, f"非有效的 zstd 压缩包 (头部: {magic.hex()})"
                return True, ""
            except subprocess.TimeoutExpired:
                return False, "zstd 校验超时"
            if result.returncode != 0:
                msg = (result.stderr.strip() or result.stdout.strip())[:200]
                return False, f"tar.zst 损坏: {msg}"
            return True, ""

        # .zip
        if ext == ".zip":
            import zipfile
            try:
                with zipfile.ZipFile(filepath, "r") as zf:
                    bad = zf.testzip()
                    if bad:
                        return False, f"zip 损坏: {bad}"
                return True, ""
            except (zipfile.BadZipFile, EOFError, OSError) as e:
                return False, f"zip 损坏: {e}"

        # .exe — check MZ header
        if ext == ".exe":
            # A truncated download keeps the MZ header but loses most of the
            # payload; every installer we fetch is far bigger than this floor.
            if path.stat().st_size < 64 * 1024:
                return False, "可执行文件被截断（小于 64 KiB）"
            try:
                with open(filepath, "rb") as f:
                    header = f.read(2)
                    if header != b"MZ":
                        return False, f"非有效的 PE 可执行文件 (头部: {header.hex()})"
                return True, ""
            except OSError as e:
                return False, f"无法读取文件: {e}"

        # For unknown types, only check non-empty
        return True, ""

    def _download_and_verify(self, url: str, dest_path: str,
                             progress_callback: Callable = None,
                             label: str = "",
                             retries: int = 1,
                             cancel_event=None) -> tuple:
        """Download a file and verify its integrity, retrying if corrupted.

        Returns (success: bool, error: str).
        """
        for attempt in range(retries + 1):
            ok, err = self._download_file(url, dest_path, progress_callback,
                                          label, cancel_event=cancel_event)
            if not ok:
                return False, err

            valid, msg = self._verify_file(dest_path)
            if valid:
                return True, ""

            # File corrupt — remove and retry
            if progress_callback:
                progress_callback(0, 100, f"文件损坏，正在重新下载 {label}...")
            try:
                os.remove(dest_path)
            except OSError:
                pass

            if attempt < retries:
                continue

            return False, f"文件完整性验证失败 (已重试{retries}次): {msg}"

        return False, "未知错误"

    def _install_redist_exe(self, component_name: str, info: dict,
                            bottle_path: str,
                            progress_callback: Callable = None,
                            cancel_event=None) -> tuple:
        """Install a Microsoft redistributable downloaded from its official URL.

        Downloads the x86 and x64 packages into the component cache, runs each
        silently via wine, then verifies the runtime DLLs really are in the
        prefix and registers the DLL overrides that make Wine load them.
        """
        redist = info["redist"]
        urls = redist["urls"]
        install_args = redist.get("install_args", "/install /quiet /norestart")
        extract_msi = redist.get("extract_msi", False)
        label = info["label"]
        check_cancel(cancel_event)

        # Downloads go to the user-writable cache dir — components_dir is
        # read-only in the .deb install (root-owned /usr/lib/winbridge).
        cache_dir = self.config.cache_dir / component_name
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return False, f"无法创建缓存目录 {cache_dir}: {e}", {}, []

        # A win32 prefix can never use the x64 package; skipping it here
        # avoids downloading ~25 MB that would be discarded below.
        bottle_arch = self._bottle_arch(bottle_path)

        newer_installed = False
        local_files = []
        for arch_key, url in urls.items():
            if not url:
                continue
            if bottle_arch == "win32" and arch_key == "x64":
                continue
            file_name = Path(url).name
            local_path = str(cache_dir / file_name)
            if Path(local_path).exists():
                valid, _ = self._verify_file(local_path)
                if not valid:
                    try:
                        os.remove(local_path)
                    except OSError:
                        pass
            if not Path(local_path).exists():
                if progress_callback:
                    progress_callback(0, 100, f"正在下载 {label} ({arch_key})...")
                ok, err = self._download_and_verify(
                    url, local_path, progress_callback, f"{label} {arch_key}",
                    cancel_event=cancel_event)
                if not ok:
                    return False, err, {}, []
            local_files.append(local_path)

        if not local_files:
            return False, "redist 配置缺少下载链接", {}, []

        # Some Microsoft packages (e.g. the MSXML 6.0 security update) are
        # self-extracting CABs that don't install cleanly under wine with
        # silent flags. Extract the inner DLLs with cabextract and copy them
        # into the bottle instead — same approach winetricks uses.
        if extract_msi:
            return self._install_redist_extract(
                label, local_files, bottle_path, progress_callback,
                redist.get("overrides", {}), cancel_event)

        success_codes = set(redist.get("success_codes", (0,)))

        # Run each installer silently via wine (x86 first, then x64). App-wide
        # overrides (e.g. *msxml3=native) crash Microsoft installers, so they
        # are suspended for the whole run and restored afterwards.
        with self._suspended_app_overrides(bottle_path):
            for local_path in local_files:
                check_cancel(cancel_event)
                pkg_name = Path(local_path).name
                if bottle_arch == "win32" and "x64" in pkg_name:
                    continue  # a 64-bit redistributable is useless in a win32 prefix
                if progress_callback:
                    progress_callback(0, 100, f"正在安装 {label} ({pkg_name}) 到容器...")
                wine = self._wine_for_bottle(bottle_path)
                env = wine.environment()
                env["WINEPREFIX"] = bottle_path
                env["WINEDLLOVERRIDES"] = "winemenubuilder.exe=d"
                wine_bin = wine.wine_path
                env["WINE"] = wine_bin
                cmd = [wine_bin, local_path] + install_args.split()
                try:
                    result = self._run_grouped(
                        cmd, env, 900, text=True, encoding="utf-8",
                        errors="replace")
                except subprocess.TimeoutExpired:
                    return False, f"安装超时（900秒）: {pkg_name}", {}, []
                if result.returncode not in success_codes:
                    err_out = (result.stderr.strip() or result.stdout.strip()
                               or f"退出码 {result.returncode}")
                    return False, f"{pkg_name} 安装失败: {err_out}", {}, []
                if result.returncode == 1638:
                    newer_installed = True

        # The redistributable's own MSI skips files when Wine's builtin
        # reports a higher version (wine bug 57518), leaving a runtime that
        # looks installed but cannot load. Overlay the core DLLs straight
        # from the package, then make Wine actually prefer the native ones.
        check_cancel(cancel_event)
        if newer_installed:
            # 1638 = "a newer version is already installed". Copying this
            # package's DLLs over the newer ones would downgrade the runtime.
            if progress_callback:
                progress_callback(90, 100,
                                  f"{label}: 已存在更高版本，跳过文件覆盖")
            problems = ""
        else:
            problems = self._overlay_redist_dlls(
                label, local_files, bottle_path,
                list(redist.get("verify_dlls", {})), progress_callback)
        if problems:
            return False, problems, {}, []

        overrides = redist.get("overrides", {})
        ok, err = self._set_dll_overrides(bottle_path, overrides, progress_callback)
        if not ok:
            return False, err, {}, []

        if progress_callback:
            progress_callback(100, 100, f"{label} 安装完成")
        # An MSI install is not reversible by copying files back — uninstall
        # only drops the record and the overrides, so no files are tracked.
        return True, "", overrides, []

    @staticmethod
    def _payload_matches_arch(path, arch_key: str) -> bool:
        """Whether a PE file's machine type fits 'x86' / 'x64'."""
        is_64bit = pe_is_64bit(path)
        if is_64bit is None:
            return True
        return is_64bit if arch_key == "x64" else not is_64bit

    @staticmethod
    def _cab_member_base(name: str) -> str:
        """Normalize a cab member name ('msvcp140.dll_x86' → 'msvcp140')."""
        base = name.lower()
        for suffix in ("_x86", "_x64", "_amd64"):
            if base.endswith(suffix):
                base = base[:-len(suffix)]
                break
        if base.endswith(".dll"):
            base = base[:-4]
        return base

    def _overlay_redist_dlls(self, label: str, packages: list, bottle_path: str,
                             dll_names: list,
                             progress_callback: Callable = None) -> str:
        """Ensure the core runtime DLLs in the prefix are the package's own.

        Some installers silently skip a DLL whose Wine builtin reports a newer
        version (wine bug 57518). Cab members are matched by name and sorted
        by PE machine type, so this does not depend on how a given package
        release names its cabs or suffixes its members.

        Returns "" on success, an error message otherwise.
        """
        if not dll_names:
            return ""
        targets = self._system_dirs(bottle_path)
        wanted = [self._dll_override_name(name) for name in dll_names]

        missing = [(name, key, target) for name in wanted
                   for key, target in targets.items()
                   if target and not (target / f"{name}.dll").exists()]
        if not missing:
            return ""

        if progress_callback:
            progress_callback(98, 100, f"正在补齐 {label} 运行时文件...")

        extract_root = tempfile.mkdtemp(prefix=f"winbridge_{label}_runtime_")
        try:
            cabs = Path(extract_root) / "cabs"
            files = Path(extract_root) / "files"
            cabs.mkdir()
            files.mkdir()
            for package in packages:
                subprocess.run(
                    ["cabextract", "-q", "-L", "-F", "a*", "-d", str(cabs), package],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=180)
            for cab in sorted(cabs.iterdir()):
                subprocess.run(
                    ["cabextract", "-q", "-L", "-d", str(files), str(cab)],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=300)

            available = {}
            for member in files.iterdir():
                if not member.is_file():
                    continue
                available.setdefault(self._cab_member_base(member.name), []).append(member)

            unresolved = []
            for name, key, target in missing:
                sources = [f for f in available.get(name, [])
                           if self._payload_matches_arch(f, key)]
                if not sources:
                    unresolved.append(f"{name}.dll({key})")
                    continue
                if not self._install_dll_file(sources[0], target / f"{name}.dll"):
                    unresolved.append(f"{name}.dll({key}, 写入失败)")

            if unresolved:
                return (f"运行时文件缺失：{', '.join(unresolved)}"
                        f"（安装程序未写入，也无法从安装包中提取）")
            return ""
        except (OSError, subprocess.SubprocessError) as e:
            return f"补齐运行时文件失败: {e}"
        finally:
            shutil.rmtree(extract_root, ignore_errors=True)

    def _install_redist_extract(self, label: str, local_files: list,
                                bottle_path: str,
                                progress_callback: Callable = None,
                                overrides: dict = None,
                                cancel_event=None) -> tuple:
        """Install a Microsoft package by extracting DLLs with cabextract.

        Used for packages (e.g. MSXML 6.0 security updates) that are
        self-extracting CABs which don't install cleanly under wine with
        silent flags. Extracts the inner .msi, then the DLLs, and copies
        them into the bottle's system dirs — same approach winetricks uses.
        """
        if progress_callback:
            progress_callback(0, 100, f"正在提取 {label}...")

        check_cancel(cancel_event)
        extract_dir = tempfile.mkdtemp(prefix=f"winbridge_{label}_")
        try:
            # Level 1: self-extracting .exe → .msi
            for exe in local_files:
                result = subprocess.run(
                    ["cabextract", "-L", "-d", extract_dir, exe],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=120)
                if result.returncode != 0 and "no valid cabinets" in result.stdout:
                    return False, "不是有效的 CAB 文件，下载可能不完整", {}, []

            # Level 2: .msi → DLLs
            msi_files = list(Path(extract_dir).glob("*.msi"))
            if not msi_files:
                return False, "提取后未找到 .msi 文件", {}, []
            for msi in msi_files:
                result = subprocess.run(
                    ["cabextract", "-L", "-d", extract_dir, str(msi)],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=120)
                if result.returncode != 0 and "no valid cabinets" in result.stdout:
                    return False, f"无法从 {msi.name} 提取文件", {}, []

            targets = self._system_dirs(bottle_path)

            copied = 0
            installed_files = []
            # DLLs extracted from the MSI carry GUID-suffixed names
            # (e.g. msxml6.dll.86F857F6_A743_463D_B2FE_98CB5F727E09), so
            # match the ".dll." pattern and classify 32/64-bit by the PE
            # header instead of hardcoding GUIDs.
            for dll in Path(extract_dir).iterdir():
                if not dll.is_file():
                    continue
                name_lower = dll.name.lower()
                if ".dll." not in name_lower:
                    continue
                base = name_lower.split(".dll.")[0] + ".dll"
                key = "x64" if pe_is_64bit(dll) else "x86"
                target = targets.get(key)
                if not target:
                    continue  # 64-bit payload in a win32 prefix
                dst = target / base
                if not self._install_dll_file(dll, dst):
                    continue
                installed_files.append(self._windows_relative(bottle_path, dst))
                copied += 1

            if copied == 0:
                return False, "未找到可复制的 DLL 文件", {}, []

            overrides = overrides or {}
            missing = sorted({f"{name}.dll" for name in overrides
                              for target in targets.values()
                              if target and not (target / f"{name}.dll").exists()})
            if missing:
                return False, f"提取后缺少 {', '.join(missing)}", {}, []

            ok, err = self._set_dll_overrides(bottle_path, overrides, progress_callback)
            if not ok:
                return False, err, {}, []

            if progress_callback:
                progress_callback(100, 100, f"{label} 安装完成（{copied} 个文件）")
            return True, "", overrides, installed_files

        except subprocess.TimeoutExpired:
            return False, "提取超时", {}, []
        except InstallCancelled:
            raise
        except Exception as e:
            return False, str(e), {}, []
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    @staticmethod
    def _extract_archive(archive_path: str, dest_dir: str) -> tuple:
        """Extract a .tar.gz / .tar.xz / .tar.zst archive into dest_dir.

        Returns (success: bool, error: str).
        """
        path = str(archive_path)
        if path.lower().endswith((".tar.zst", ".tzst")):
            # tarfile (as of Python 3.13) has no zstd support — stream the
            # decompressed bytes from the zstd CLI straight into tarfile.
            err_file = tempfile.TemporaryFile()
            try:
                proc = subprocess.Popen(["zstd", "-dc", path],
                                        stdout=subprocess.PIPE,
                                        stderr=err_file)
            except FileNotFoundError:
                return False, "未找到 zstd 命令，无法解压 .tar.zst（请安装 zstd）"
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    _extract_all(tf, dest_dir)
            except (tarfile.TarError, EOFError, OSError) as e:
                proc.kill()
                proc.wait()
                return False, f"解压失败: {e}"
            finally:
                if proc.stdout:
                    proc.stdout.close()
            err_file.seek(0)
            err_out = err_file.read().decode("utf-8", "replace").strip()
            err_file.close()
            if proc.wait() != 0:
                return False, f"zstd 解压失败: {err_out[:200]}"
            return True, ""

        try:
            with tarfile.open(path, "r:*") as tf:
                _extract_all(tf, dest_dir)
            return True, ""
        except (tarfile.TarError, EOFError, OSError) as e:
            return False, f"解压失败: {e}"

    def _install_precompiled_tarball(self, component_name: str, info: dict,
                                     bottle_path: str,
                                     progress_callback: Callable = None,
                                     cancel_event=None) -> tuple:
        """Install a precompiled component (DXVK/VKD3D/FAudio) from a release tarball.

        Needs no meson/ninja: download, extract, copy the 32/64-bit DLLs into
        the bottle and register the overrides that make Wine load them.
        """
        gc = info["gitcode"]
        label = info["label"]
        version = gc["version"]
        tarball_url = gc["tarball_url"]
        tarball_file = gc.get("tarball_file", tarball_url.split("/")[-1])
        dlls = list(gc.get("dlls", []))
        all_dlls = bool(gc.get("all_dlls"))
        override_mode = gc.get("override_mode", "native")

        if progress_callback:
            progress_callback(0, 100, f"准备安装 {label} {version}...")

        cache_dir = self.config.cache_dir / component_name
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return False, f"无法创建缓存目录 {cache_dir}: {error}", {}, []
        local_path = str(cache_dir / tarball_file)

        # Reuse a cached archive instead of downloading it again
        if Path(local_path).exists():
            valid, _ = self._verify_file(local_path)
            if not valid:
                try:
                    os.remove(local_path)
                except OSError:
                    pass
        if not Path(local_path).exists():
            if progress_callback:
                progress_callback(30, 100, f"正在下载 {label}...")
            ok, err = self._download_and_verify(
                tarball_url, local_path, progress_callback, label,
                cancel_event=cancel_event)
            if not ok:
                return False, err, {}, []

        pinned = gc.get("sha256", "")
        if not self._pinned_ok(local_path, pinned):
            # A mirror could have served something else; release assets are
            # immutable, so drop it and take one more fresh copy.
            with contextlib.suppress(OSError):
                os.remove(local_path)
            ok, err = self._download_and_verify(
                tarball_url, local_path, progress_callback, label,
                cancel_event=cancel_event)
            if not ok:
                return False, err, {}, []
            if not self._pinned_ok(local_path, pinned):
                return False, (f"{label} 的校验值与发布页不符，已拒绝安装"
                               "（镜像可能被篡改，请换网络重试）"), {}, []

        check_cancel(cancel_event)
        if progress_callback:
            progress_callback(70, 100, f"正在解压 {label}...")
        extract_dir = tempfile.mkdtemp(prefix=f"winbridge_{component_name}_")
        try:
            ok, err = self._extract_archive(local_path, extract_dir)
            if not ok:
                return False, err, {}, []

            arch = self._bottle_arch(bottle_path)
            targets = self._system_dirs(bottle_path, arch)
            src_dir = self._locate_package_root(Path(extract_dir))

            copied: Dict[str, List[str]] = {}
            installed_files: List[str] = []
            for arch_key, dir_names in (("x86", BIN_DIR_32), ("x64", BIN_DIR_64)):
                target = targets.get(arch_key)
                if not target:
                    continue
                source = self._find_bin_dir(src_dir, dir_names)
                if not source:
                    continue
                names = (sorted(p.stem for p in source.glob("*.dll"))
                         if all_dlls or not dlls else dlls)
                target.mkdir(parents=True, exist_ok=True)
                for name in names:
                    src_dll = source / f"{name}.dll"
                    if not src_dll.exists():
                        continue
                    # Never place a 64-bit DLL in syswow64 (or vice versa):
                    # Wine silently ignores a wrong-arch payload.
                    if not self._payload_matches_arch(src_dll, arch_key):
                        continue
                    dst = target / f"{name}.dll"
                    if not self._install_dll_file(src_dll, dst):
                        return False, f"写入 {dst.name} 失败", {}, []
                    copied.setdefault(arch_key, []).append(name)
                    installed_files.append(
                        self._windows_relative(bottle_path, dst))

            if not copied:
                return False, "未找到任何需要安装的 DLL 文件", {}, []
            if arch == "win64" and "x64" not in copied:
                return False, f"{label} 压缩包中没有 64 位 DLL，无法安装到 64 位容器", {}, []

            overrides = {name: override_mode
                         for names in copied.values() for name in names}
            ok, err = self._set_dll_overrides(bottle_path, overrides, progress_callback)
            if not ok:
                return False, err, {}, []

            total = sum(len(names) for names in copied.values())
            note = ""
            if arch == "win64" and "x86" not in copied:
                # e.g. FAudio 20.07 ships x64 only (upstream dropped the
                # broken 32-bit builds) — 32-bit programs keep the builtin.
                note = "；此版本不含 32 位 DLL，32 位程序仍使用内置版本"
            if progress_callback:
                progress_callback(100, 100,
                                  f"{label} {version} 安装完成（{total} 个文件）{note}")
            return True, "", overrides, installed_files

        except Exception as e:
            return False, str(e), {}, []
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    def _install_directx_redist(self, component_name: str, info: dict,
                                bottle_path: str,
                                progress_callback: Callable = None,
                                cancel_event=None) -> tuple:
        """Install a DirectX redist component by downloading and extracting DLLs."""
        gc = info["gitcode"]
        label = info["label"]
        gc_label = gc.get("label", label)
        version = gc["version"]
        redist_url = gc["redist_url"]
        redist_file = gc["redist_file"]
        dlls = gc["dlls"]
        check_cancel(cancel_event)

        if progress_callback:
            progress_callback(0, 100, f"准备安装 {gc_label} {version}...")

        # Downloads go to the user-writable cache dir — components_dir is
        # read-only in the .deb install (root-owned /usr/lib/winbridge).
        cache_dir = self.config.cache_dir / component_name
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return False, f"无法创建缓存目录 {cache_dir}: {e}", {}, []
        local_path = str(cache_dir / redist_file)

        # Download the redist if not cached
        if not Path(local_path).exists():
            ok, err = self._download_and_verify(
                redist_url, local_path, progress_callback, gc_label,
                cancel_event=cancel_event)
            if not ok:
                return False, err, {}, []
        else:
            valid, msg = self._verify_file(local_path)
            if not valid:
                try:
                    os.remove(local_path)
                except OSError:
                    pass
                ok, err = self._download_and_verify(
                    redist_url, local_path, progress_callback, gc_label,
                    cancel_event=cancel_event)
                if not ok:
                    return False, f"缓存损坏，重新下载失败: {err}", {}, []

        pinned = gc.get("sha256", "")
        if not self._pinned_ok(local_path, pinned):
            with contextlib.suppress(OSError):
                os.remove(local_path)
            ok, err = self._download_and_verify(
                redist_url, local_path, progress_callback, gc_label,
                cancel_event=cancel_event)
            if not ok:
                return False, err, {}, []
            if not self._pinned_ok(local_path, pinned):
                return False, (f"{gc_label} 的校验值与微软发布页不符，"
                               "已拒绝提取"), {}, []

        check_cancel(cancel_event)
        if progress_callback:
            progress_callback(50, 100, f"正在提取 {gc_label}...")

        # The redist's cab files are named <name>_x86.cab / <name>_x64.cab —
        # there is no "amd64" spelling, so map the config's arch keys first.
        cab_suffix = {"x86": "x86", "x64": "x64", "amd64": "x64"}
        targets = self._system_dirs(bottle_path)

        extract_dir = tempfile.mkdtemp(prefix=f"winbridge_{component_name}_")
        try:
            # First extraction: self-extracting .exe → .cab files
            result = subprocess.run(
                ["cabextract", "-L", "-d", extract_dir, local_path],
                capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=180
            )
            if result.returncode != 0 and "no valid cabinets" in result.stdout:
                return False, "不是有效的 CAB 文件，下载可能不完整", {}, []

            installed, missing, installed_files = [], [], []
            staged = Path(extract_dir) / "dlls"
            for dll_name, arches in dlls.items():
                for arch in arches:
                    arch_key = "x64" if cab_suffix.get(arch, arch) == "x64" else "x86"
                    target = targets.get(arch_key)
                    if not target:
                        continue  # 64-bit payload in a win32 prefix
                    suffix = cab_suffix.get(arch, arch)
                    cab_files = sorted(Path(extract_dir).glob(
                        f"*{dll_name.replace('.dll', '')}*{suffix}*.cab"))
                    stage_dir = staged / arch_key
                    stage_dir.mkdir(parents=True, exist_ok=True)
                    extracted = False
                    for cab_path in cab_files:
                        dll_result = subprocess.run(
                            ["cabextract", "-L", "-F", dll_name, str(cab_path),
                             "-d", str(stage_dir)],
                            capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=60)
                        if dll_result.returncode == 0 and (stage_dir / dll_name).exists():
                            extracted = True
                            break
                    if extracted:
                        dst = target / dll_name
                        if not self._install_dll_file(stage_dir / dll_name, dst):
                            return False, f"写入 {dll_name} 失败", {}, []
                        installed_files.append(
                            self._windows_relative(bottle_path, dst))
                        installed.append(f"{dll_name}({arch_key})")
                    else:
                        missing.append(f"{dll_name}({arch_key})")

            if not installed:
                return False, f"未找到任何需要安装的 DLL 文件（缺少 {', '.join(missing)}）", {}, []
            if missing:
                return False, (f"以下 DLL 未能从 {redist_file} 中提取：{', '.join(missing)}\n"
                               f"安装不完整，相关程序仍会提示缺少 DLL。"), {}, []

            # winetricks overrides these as native ("native" alone: the DLL is
            # required, not optional like a native,builtin fallback).
            overrides = {self._dll_override_name(name): "native" for name in dlls}
            ok, err = self._set_dll_overrides(bottle_path, overrides, progress_callback)
            if not ok:
                return False, err, {}, []

            if progress_callback:
                progress_callback(100, 100, f"{gc_label} 安装完成 ({len(installed)} 个文件)")

            return True, "", overrides, installed_files

        except subprocess.TimeoutExpired:
            return False, "提取超时", {}, []
        except Exception as e:
            return False, str(e), {}, []
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    def _install_direct(self, component_name: str, info: dict,
                        bottle_path: str,
                        progress_callback: Callable = None,
                        cancel_event=None) -> tuple:
        """Direct install from pre-cached files — bypasses winetricks entirely.

        For components like allfonts that have a "direct" flag, this method
        copies all pre-cached font files from the project-integrated
        components/ directory into the bottle's Fonts dir, then registers
        them in the Wine registry. No subprocess is spawned, so there is
        zero risk of hanging.
        """
        if progress_callback:
            progress_callback(0, 100, f"正在安装 {info['label']}...")

        check_cancel(cancel_event)
        fonts_dir = Path(bottle_path) / "drive_c" / "windows" / "Fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)

        cache_roots = self._payload_dirs()
        if not cache_roots:
            friendly = " / ".join(
                str(Path(self.config.components_dir) / name)
                for name in getattr(self.config, "PRESET_DIR_NAMES",
                                    Config.PRESET_DIR_NAMES))
            return False, (
                f"没有找到预置字体缓存：{friendly}\n"
                "可先安装 Core Fonts / CJK Fonts 组件，或把预置包放到上述目录。"
            ), {}, []

        total = 0
        # Walk all subdirectories (calibri/, cambria/, corefonts/, etc.)
        for cache_root in cache_roots:
            for pkg_dir in cache_root.iterdir():
                if not pkg_dir.is_dir():
                    continue
                for font_file in pkg_dir.iterdir():
                    if not font_file.is_file():
                        continue
                    ext = font_file.suffix.lower()
                    if ext not in (".ttf", ".ttc", ".otf"):
                        continue
                    dst = fonts_dir / font_file.name
                    try:
                        shutil.copy2(str(font_file), str(dst))
                        total += 1
                    except OSError:
                        continue

        if progress_callback:
            progress_callback(80, 100, f"正在注册字体到 Wine 注册表...")

        # Register every font in the bottle's Fonts dir
        try:
            w = self._wine_for_bottle(bottle_path)
            registered = w.register_all_fonts(bottle_path)
        except Exception:
            registered = 0

        if progress_callback:
            progress_callback(100, 100, f"{info['label']} 安装完成（{total} 字体，{registered} 已注册）")

        return True, "", {}, []

    @staticmethod
    def _cab_integrity_ok(path) -> bool:
        """Whether an MSI/CAB payload is structurally complete.

        A truncated preset MSI still looks like a valid container (msxml3 was
        shipped at 651KB instead of 1MB) but has no readable cabinets, so
        winetricks "installs" nothing while printing progress. `cabextract -t`
        walks the folders and catches exactly that.

        Files that are not MSI/CAB containers, or too large to test quickly,
        are accepted — this must never block an install on a false positive.
        """
        path = Path(path)
        try:
            size = path.stat().st_size
            with open(path, "rb") as handle:
                magic = handle.read(4)
        except OSError:
            return False
        if magic not in (b"\xd0\xcf\x11\xe0", b"MSCF") or size > 128 * 1024 * 1024:
            return True
        try:
            result = subprocess.run(
                ["cabextract", "-t", str(path)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return True  # cannot verify — don't block

    def _install_msi_assets(self, info: dict, bottle_path: str,
                            progress_callback: Callable = None) -> tuple:
        """Install DLLs straight out of a component's MSI.

        Wine 11's msiexec returns 84 ("summary information" read error) for the
        2005-era msxml3 MSI while still unpacking the files, so winetricks
        treats the verb as failed and skips its follow-up x64 step. Extracting
        the DLLs ourselves is deterministic and also repairs a prefix where a
        truncated preset MSI installed nothing.

        Returns (success, installed files).
        """
        spec = info.get("msi_assets")
        if not spec:
            return False, []
        cache_msi = (Path(self.config.cache_dir) / "winetricks"
                     / spec["cache_dir"] / spec["file"])
        preset_msi = next(
            (root / spec["cache_dir"] / spec["file"]
             for root in self._preset_dirs()
             if (root / spec["cache_dir"] / spec["file"]).exists()),
            cache_msi)
        msi_path = cache_msi if cache_msi.exists() else preset_msi
        if not msi_path.exists():
            msi_path.parent.mkdir(parents=True, exist_ok=True)
            ok, _ = self._download_and_verify(
                spec["url"], str(msi_path), progress_callback, info["label"])
            if not ok:
                return False, []
        if not self._cab_integrity_ok(msi_path):
            # The preset ships read-only in the .deb, so deleting it does
            # nothing; fall back to downloading a good copy into the user
            # cache (this is the repair path the docstring promises).
            with contextlib.suppress(OSError):
                msi_path.unlink()
            cache_msi.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(OSError):
                cache_msi.unlink()
            ok, _ = self._download_and_verify(
                spec["url"], str(cache_msi), progress_callback,
                info["label"])
            if not ok or not self._cab_integrity_ok(cache_msi):
                return False, []
            msi_path = cache_msi

        targets = self._system_dirs(bottle_path)
        extract_dir = tempfile.mkdtemp(prefix=f"winbridge_{info['label']}_msi_")
        installed_files = []
        try:
            subprocess.run(
                ["cabextract", "-q", "-L", "-d", extract_dir, str(msi_path)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=180)
            members = {}
            for member in Path(extract_dir).iterdir():
                if not member.is_file():
                    continue
                name = member.name.lower()
                # MSI stores payloads with a GUID suffix: msxml3.dll.c8c0…
                base = name.split(".dll")[0] + ".dll" if ".dll" in name else name
                members.setdefault(base, []).append(member)

            for asset, arches in (spec.get("assets") or {}).items():
                for arch in arches:
                    arch_key = "x64" if arch in ("x64", "amd64") else "x86"
                    target_dir = targets.get(arch_key)
                    sources = [m for m in members.get(asset.lower(), [])
                               if self._payload_matches_arch(m, arch_key)]
                    if not target_dir or not sources:
                        continue
                    destination = target_dir / asset
                    if self._install_dll_file(sources[0], destination):
                        installed_files.append(
                            self._windows_relative(bottle_path, destination))
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

        return bool(installed_files), installed_files

    @staticmethod
    def _sha256_file(path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _predownload_winetricks_files(self, info: dict, wt_cache: Path,
                                      progress_callback: Callable = None,
                                      cancel_event=None):
        """Fetch winetricks' big payloads with our parallel downloader.

        winetricks pulls these from the same Microsoft URLs over a single
        curl connection, which is markedly slower from CN. Downloading them
        here (sha256-verified) lets winetricks reuse its cache and skip its
        own download entirely.
        """
        for entry in info.get("winetricks_files", []) or []:
            destination = wt_cache / entry["cache_dir"] / entry["file"]
            expected = (entry.get("sha256") or "").lower()
            if destination.exists():
                if not expected or self._sha256_file(destination) == expected:
                    continue
                with contextlib.suppress(OSError):
                    os.remove(destination)

            destination.parent.mkdir(parents=True, exist_ok=True)
            ok, err = self._download_and_verify(
                entry["url"], str(destination), progress_callback,
                info["label"], cancel_event=cancel_event)
            if not ok:
                # Fall through: winetricks will download it itself.
                continue
            if expected and self._sha256_file(destination) != expected:
                # A mirror/proxy served something else — never leave it where
                # winetricks would pick it up without checking.
                with contextlib.suppress(OSError):
                    os.remove(destination)
                if progress_callback:
                    progress_callback(0, 100, f"{entry['file']} 校验失败，改用官方源重试...")

    def _install_via_winetricks(self, component_name: str, info: dict,
                                bottle_path: str,
                                progress_callback: Callable = None,
                                cancel_event=None) -> tuple:
        """Install a component via winetricks with real-time output."""
        check_cancel(cancel_event)
        if progress_callback:
            estimate = info.get("estimated_minutes")
            hint = (f"，预计 {estimate} 分钟左右（微软安装器在 Wine 下较慢）"
                    if estimate else "")
            progress_callback(0, 100, f"正在安装 {info['label']}...{hint}")

        error_lines = []

        # winetricks drives Microsoft installers (dotnet40/ndp48, msxml, ...)
        # which crash with 0xe06d7363 when app-wide overrides are active.
        suspended = self._suspend_app_overrides(bottle_path)
        try:
            wine = self._wine_for_bottle(bottle_path)
            # winetricks writes overrides itself; remember the state first so
            # only *its* changes are recorded on the bottle. Reading the whole
            # key back used to attribute DXVK's overrides to every component.
            overrides_before = self._read_dll_overrides(wine, bottle_path)
            fonts_before = self._font_names(bottle_path)
            env = wine.environment()
            env["WINEPREFIX"] = bottle_path
            # Disable mono/gecko auto-install (wineboot tries to download
            # them on first run, which hangs in CN networks). Also suppress
            # wine debug output to reduce noise on the pipe.
            env["WINEDLLOVERRIDES"] = "mscoree=d;winemenubuilder.exe=d"
            env["WINEDEBUG"] = "-all,fixme-all"
            env["WINE"] = wine.wine_path
            # winetricks finds the server next to $WINE, but setting it
            # explicitly keeps a system wineserver from being picked when
            # the bottle uses a downloaded runner.
            env["WINESERVER"] = wine.wineserver_path
            # Verbs that need their own override set (dotnet48 runs its
            # installer with fusion=b and must not have mscoree disabled).
            env.update(info.get("winetricks_env", {}))
            # Advisory only: the shipped winetricks regenerates its metadata
            # into a per-run workdir and overwrites this variable, so composite
            # verbs (allfonts/cjkfonts) always work without the project tree.
            # Kept so an older/patched winetricks that honours it still can.
            project_root = Path(__file__).resolve().parent.parent.parent
            metadata_dir = project_root / "winetricks" / "metadata"
            if metadata_dir.exists():
                env["WINETRICKS_METADATA"] = str(metadata_dir)
            # Force winetricks to use curl instead of aria2c. aria2c hangs on
            # some SourceForge URLs in CN networks (0 B/s until timeout), which
            # freezes the UI. curl is more resilient and respects our timeouts.
            env["WINETRICKS_DOWNLOADER"] = "curl"
            # The shipped winetricks has a mirror patch: it tries these
            # prefixes for github.com/raw.githubusercontent.com URLs, one per
            # attempt, then falls back to the original URL. (Upstream
            # winetricks has no such variable — this tree does.)
            env["WINETRICKS_GH_MIRROR"] = " ".join(GITHUB_MIRRORS)
            # Force winetricks to trust the local cache without sha256
            # verification. Our pre-downloaded files in components/ may not
            # match winetricks's recorded sha (different mirror, re-packed),
            # and sha mismatch in -q mode triggers w_askpermission which
            # hangs the install. WINETRICKS_FORCE=1 skips the check entirely.
            env["WINETRICKS_FORCE"] = "1"
            # Use the user-writable cache dir as the winetricks download
            # cache — components_dir is read-only in the .deb install
            # (root-owned /usr/lib/winbridge), and writing there fails with
            # "mkdir: cannot create directory ... Permission denied".
            # NOTE: winetricks builds W_CACHE = ${XDG_CACHE_HOME}/winetricks
            # and does NOT read the WINETRICKS_CACHE env var, so we must set
            # XDG_CACHE_HOME pointing at the parent of our "winetricks/" subdir.
            wt_cache = self.config.cache_dir / "winetricks"
            if not wt_cache.exists():
                wt_cache.mkdir(parents=True, exist_ok=True)
            env["XDG_CACHE_HOME"] = str(self.config.cache_dir)

            # Link pre-cached component files (shipped read-only in the deb,
            # or pre-downloaded in the source tree) into the user cache dir
            # so winetricks can reuse them instead of re-downloading.
            # e.g. msxml3 needs win7sp1's windows6.1-KB976932-X64.exe — if we
            # don't link it, winetricks re-downloads it (947MB) and a partial
            # download (e.g. 853MB) breaks cabextract with a silent failure.
            preset_roots = self._preset_dirs()
            if not preset_roots and progress_callback:
                # No presets at all: everything comes off the network, which
                # is exactly where the big payloads (win7sp1, dotnet48) fail
                # on a slow link. Say so instead of looking like a hang —
                # unless the cache already has them, which is the common case
                # after "下载组件文件（不安装）".
                pending = [entry["file"] for entry
                           in (info.get("winetricks_files") or [])
                           if not (wt_cache / entry["cache_dir"]
                                   / entry["file"]).exists()]
                if info.get("winetricks_files") and not pending:
                    progress_callback(2, 100, "组件文件已在缓存，无需联网下载")
                else:
                    detail = ("：" + "、".join(pending)) if pending else ""
                    progress_callback(
                        2, 100,
                        f"未找到预置缓存，本次安装要联网下载{detail}（较慢）")
            for preset_root in preset_roots:
                try:
                    for pkg_dir in preset_root.iterdir():
                        if not pkg_dir.is_dir():
                            continue
                        target_pkg = wt_cache / pkg_dir.name
                        target_pkg.mkdir(parents=True, exist_ok=True)
                        for preset_file in pkg_dir.iterdir():
                            if not preset_file.is_file():
                                continue
                            if not self._cab_integrity_ok(preset_file):
                                # Truncated MSI/CAB (msxml3 shipped at 651KB
                                # instead of 1MB). Handing it to winetricks
                                # makes it "install" nothing while printing
                                # progress, so let winetricks download it.
                                if progress_callback:
                                    progress_callback(
                                        50, 100,
                                        f"预置文件 {preset_file.name} 校验失败，将重新下载")
                                continue
                            target_file = target_pkg / preset_file.name
                            if target_file.exists():
                                # Keep it only if it's the same size and still
                                # complete — a partial download or a broken
                                # preset must be replaced.
                                if (target_file.stat().st_size
                                        == preset_file.stat().st_size
                                        and self._cab_integrity_ok(target_file)):
                                    continue
                                try:
                                    target_file.unlink()
                                except OSError:
                                    continue
                            try:
                                target_file.symlink_to(preset_file)
                            except OSError:
                                pass
                except OSError:
                    pass

            # Get winetricks' own large payloads through the parallel
            # downloader first, so it doesn't crawl them over one connection.
            self._predownload_winetricks_files(
                info, wt_cache, progress_callback, cancel_event)
            check_cancel(cancel_event)

            process = subprocess.Popen(
                # No stdbuf: its LD_PRELOAD libstdbuf.so leaks into every wine
                # child, and a 32-bit installer aborts with
                # "ld.so: … Assertion `new->l_relocated' failed". winetricks is
                # a bash script (each echo is a write syscall), so its own
                # progress still shows up promptly; wine's own output isn't
                # needed in real time.
                [self._winetricks_path, "-q", info["verb"]],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,  # unbuffered for real-time \r progress
                start_new_session=True,
            )

            # Read output char by char to handle \r (wget/curl progress)
            last_msg = ""
            buf = ""

            def is_error_line(line: str) -> bool:
                """Check if a line looks like an error worth reporting."""
                lower = line.lower().strip()
                # ld.so noise from stdbuf's LD_PRELOAD on 32-bit wine
                # processes ("wrong ELF class: ELFCLASS64") is harmless —
                # it only means the 64-bit libstdbuf.so was skipped.
                if "libstdbuf.so" in lower or "wrong elf class" in lower:
                    return False
                keywords = [
                    "error", "failed", "failure", "fatal", "exception",
                    "traceback", "not found", "cannot", "unable", "denied",
                    "没有那个文件", "找不到", "失败",
                ]
                return any(k in lower for k in keywords)

            full_log: List[str] = []
            log_path = None
            data_dir = getattr(self.config, "data_dir", None)
            if data_dir:
                try:
                    log_dir = Path(data_dir) / "logs"
                    log_dir.mkdir(parents=True, exist_ok=True)
                    log_path = log_dir / (
                        f"component-{component_name}-"
                        f"{time.strftime('%Y%m%d-%H%M%S')}.log")
                except OSError:
                    log_path = None

            def write_full_log():
                """Keep the whole installer output; the UI only shows 20 lines."""
                if log_path is None:
                    return ""
                try:
                    log_path.write_text("\n".join(full_log),
                                        encoding="utf-8")
                except OSError:
                    return ""
                return f"\n\n完整日志: {log_path}"

            def flush_line(line):
                """Process a complete line (ended by \n or \r)."""
                if not line.strip():
                    return
                lower = line.lower()
                # Skip the harmless ld.so LD_PRELOAD noise so it never
                # reaches the progress bar or the error log.
                if "libstdbuf.so" in lower or "wrong elf class" in lower:
                    return
                full_log.append(line)
                speed_str = self._parse_speed(line)

                if "downloading" in lower or "download" in lower:
                    if progress_callback:
                        progress_callback(50, 100, f"正在下载{speed_str}  {line[:60]}")
                elif "installing" in lower or "extracting" in lower:
                    if progress_callback:
                        progress_callback(70, 100, f"正在安装{speed_str}  {line[:60]}")
                elif "executing" in lower or "running" in lower:
                    if progress_callback:
                        progress_callback(80, 100, f"正在执行{speed_str}  {line[:60]}")
                elif "warning" in lower or "fixme" in lower:
                    pass
                elif progress_callback:
                    prefix = f"处理中{speed_str}  " if speed_str else "处理中  "
                    progress_callback(50, 100, f"{prefix}{line[:60]}")

                # Collect error lines for the final log
                if is_error_line(line):
                    error_lines.append(line.strip())

            idle_timeout = int(info.get("winetricks_idle_timeout", 300))
            idle_deadline = time.monotonic() + idle_timeout

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    self._terminate_process_group(process)
                    if progress_callback:
                        progress_callback(0, 100, f"{info['label']} 已取消")
                    raise InstallCancelled()
                if time.monotonic() > idle_deadline:
                    # No output for idle_timeout seconds — process is stuck
                    self._terminate_process_group(process)
                    if progress_callback:
                        progress_callback(0, 100, f"⏰ {info['label']} 安装无响应，已终止")
                    return (False,
                            f"安装超时（{idle_timeout} 秒没有任何输出，已终止）"
                            + write_full_log(), {}, [])

                # Poll at most a second so the cancel button reacts promptly
                wait = 1.0 if cancel_event is not None else max(
                    0.0, idle_deadline - time.monotonic())
                r, _, _ = select.select([process.stdout], [], [], wait)
                if not r:
                    continue
                idle_deadline = time.monotonic() + idle_timeout
                ch = process.stdout.read(1)
                if not ch:
                    break
                ch = ch.decode("utf-8", errors="replace")
                if ch == "\r":
                    # Carriage return — flush current line (wget/curl progress)
                    flush_line(buf)
                    buf = ""
                elif ch == "\n":
                    if buf:
                        flush_line(buf)
                        buf = ""
                else:
                    buf += ch
            # Flush remaining buffer
            if buf.strip():
                flush_line(buf)

            process.wait(timeout=600)

            success = process.returncode == 0
            error_log = "\n".join(error_lines[-20:]) if error_lines else ""
            if not success:
                error_log = (error_log + write_full_log()).strip()

            # Components whose MSI winetricks cannot drive to completion (Wine
            # 11 returns 84 for the old msxml3 MSI) are repaired by extracting
            # the needed DLLs straight from the package. Present DLLs are what
            # actually matters for the user's apps, not msiexec's exit code.
            installed_files = []
            if info.get("msi_assets"):
                repaired, installed_files = self._install_msi_assets(
                    info, bottle_path, progress_callback)
                if repaired and not success:
                    success = True
                    error_log = ""

            if progress_callback:
                if success:
                    progress_callback(100, 100, f"{info['label']} 安装完成")
                else:
                    progress_callback(0, 100, f"{info['label']} 安装失败")

            # Auto-register installed fonts into the Wine registry so GDI
            # apps can enumerate them. winetricks only copies font files
            # into drive_c/windows/Fonts/ — without registry entries the
            # apps render ALL text as boxes. Re-run on every install so
            # newly added fonts (e.g. allfonts after corefonts) get picked up.
            # The overrides winetricks just wrote are read back so the bottle
            # metadata can mirror them.
            applied_overrides = {}
            if success:
                try:
                    w = self._wine_for_bottle(bottle_path)
                    w.register_all_fonts(bottle_path)
                    after = self._read_dll_overrides(w, bottle_path)
                    applied_overrides = self._override_diff(
                        overrides_before, after)
                    # winetricks only drops font files into Fonts/; record the
                    # new ones so uninstall can take them back out.
                    for name in sorted(self._font_names(bottle_path)
                                       - fonts_before):
                        installed_files.append(f"Fonts/{name}")
                except Exception:
                    pass  # font registration is best-effort, not fatal

            # winetricks' dotnet verbs switch the prefix to win7 to install;
            # the bottle's own Windows version is put back in `finally` so a
            # failed/cancelled install does not leave it at winxp/win7.

            return success, error_log, applied_overrides, installed_files

        except subprocess.TimeoutExpired:
            self._terminate_process_group(process)
            if progress_callback:
                progress_callback(0, 100, f"⏰ {info['label']} 安装超时")
            return False, "安装超时（600秒）", {}, []
        except InstallCancelled:
            # `install()` turns this into "已取消"; swallowing it here used to
            # surface as 失败 with an empty reason.
            raise
        except Exception as e:
            err = str(e)
            if progress_callback:
                progress_callback(0, 100, f"安装失败: {err[:50]}")
            return False, err, {}, []
        finally:
            if info.get("restore_winver"):
                self._restore_windows_version(bottle_path)
            self._restore_dll_overrides(bottle_path, suspended)

    def _restore_windows_version(self, bottle_path: str):
        """Undo a winver change made by an installer (best effort)."""
        try:
            meta = json.loads(
                (Path(bottle_path) / "bottle.json").read_text("utf-8"))
        except (OSError, ValueError):
            return
        version = meta.get("windows_version")
        if not version:
            return
        try:
            self._wine_for_bottle(bottle_path).set_win_version(bottle_path,
                                                               version)
        except Exception:
            pass

    def get_available_components(self) -> List[dict]:
        """Get list of available components."""
        return [
            {
                "name": name,
                "label": info["label"],
                "description": info["description"],
                "verb": info["verb"],
            }
            for name, info in COMPONENT_MAP.items()
        ]

    def get_component_info(self, name: str) -> Optional[dict]:
        """Get component info by name."""
        return COMPONENT_MAP.get(name)