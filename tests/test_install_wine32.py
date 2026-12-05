"""Tests for the 32-bit Wine check inside packaging/install.sh.

The installer has to notice a Wine that is missing its i386 half (Debian and
Ubuntu ship it as a separate package) and repair it: enable the i386 dpkg
architecture, refresh the index, install wine32. These tests source just that
section of the script and drive it with stub commands, so nothing touches the
system and no password prompt is involved.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SECTION_START = "# ---- 32 位 Wine 支持"
SECTION_END = "# Flat archive:"

# install.sh defines these before the section under test, so the harness has
# to provide them when it sources the section on its own.
HELPERS = """
log()  { printf '[WinBridge] %s\\n' "$*"; }
warn() { printf '[WinBridge] 警告: %s\\n' "$*" >&2; }
die()  { printf '[WinBridge] 错误: %s\\n' "$*" >&2; exit 1; }
"""
SCRIPT = Path(__file__).resolve().parent.parent / "packaging" / "install.sh"

# Stub calls that only read state (dpkg --print-foreign-architectures,
# dpkg-query, apt-cache) are expected everywhere; these are the ones that
# must not appear unless the case asks for a repair.
MUTATING = ("--add-architecture", "apt-get update", "apt-get install")


def mutating(commands):
    return [line for line in commands
            if any(word in line for word in MUTATING)]

STUBS = {
    "dpkg": '''#!/bin/sh
echo "dpkg $*" >> "$STUB_LOG"
case "$1" in
    --print-foreign-architectures) printf '%s\\n' "$STUB_FOREIGN" | tr ' ' '\\n' ;;
    --add-architecture) exit 0 ;;
esac
''',
    "dpkg-query": '''#!/bin/sh
echo "dpkg-query $*" >> "$STUB_LOG"
if [ "$STUB_WINE_INSTALLED" = "1" ]; then
    printf 'install ok installed\\n'
else
    exit 1
fi
''',
    "apt-cache": '''#!/bin/sh
echo "apt-cache $*" >> "$STUB_LOG"
if [ -n "$STUB_SOURCE_FILE" ] && ! grep -q i386 "$STUB_SOURCE_FILE"; then
    printf '  Candidate: (none)\\n'
elif [ -n "$STUB_CANDIDATE" ]; then
    printf '  Candidate: %s\\n' "$STUB_CANDIDATE"
else
    printf '  Candidate: (none)\\n'
fi
''',
    "apt-get": '''#!/bin/sh
echo "apt-get $*" >> "$STUB_LOG"
if [ "$1" = "update" ] && [ -n "$STUB_UPDATE_FAILS" ]; then
    echo "E: Failed to fetch http://deb.example/deb dists/trixie/Release 404"
    echo "E: Some index files failed to download; they have been ignored"
    exit 100
fi
# A source list without i386 really cannot provide wine32.
if [ "$1" = "install" ] && [ -n "$STUB_SOURCE_FILE" ] \
        && ! grep -q i386 "$STUB_SOURCE_FILE"; then
    echo "E: Unable to locate package ${2:-wine32}"
    exit 100
fi
# Pretend the package landed, so the post-install verification can pass.
if [ "$1" = "install" ] && [ -n "$STUB_PAYLOAD_DIR" ]; then
    mkdir -p "$STUB_PAYLOAD_DIR"
    : > "$STUB_PAYLOAD_DIR/ntdll.dll"
fi
exit 0
''',
    "sudo": '''#!/bin/sh
echo "sudo $*" >> "$STUB_LOG"
exec "$@"
''',
}


class InstallerCase(unittest.TestCase):
    def setUp(self):
        text = SCRIPT.read_text(encoding="utf-8")
        start = text.index(SECTION_START)
        end = text.index(SECTION_END)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        self.section = root / "section.sh"
        self.section.write_text(text[start:end], encoding="utf-8")

        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            stub = self.bin / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        self.log = root / "stub.log"
        self.payload = root / "payload"

    def run_case(self, driver, *, foreign="amd64", wine_installed=1,
                 candidate="", payload_present=False, source_files=""):
        """Source the installer section, then run `driver` in it."""
        if payload_present:
            self.payload.mkdir(parents=True, exist_ok=True)
            (self.payload / "ntdll.dll").write_text("x")
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
            "STUB_FOREIGN": foreign,
            "STUB_WINE_INSTALLED": str(wine_installed),
            "STUB_CANDIDATE": candidate,
            "STUB_PAYLOAD_DIR": str(self.payload),
            # Only the harness dir is scanned, so the real system's
            # /usr/lib/i386-linux-gnu can never answer for us.
            "WINBRIDGE_I386_PAYLOAD_DIRS": str(self.payload),
            "WINBRIDGE_APT_SOURCE_FILES": source_files,
            "STUB_SOURCE_FILE": source_files,
            "STUB_UPDATE_FAILS": os.environ.get("CASE_UPDATE_FAILS", ""),
            "SHELL": "/bin/sh",
        }
        # The section ends with the script's own option handling, so the
        # flags have to exist before it is sourced.
        script = (
            "set -eu\n"
            "SUDO=\n"
            "CHECK_ONLY=0\n"
            "WINE32_ONLY=0\n"
            "WINE32=1\n"
            "FIX_ARCH_PINS=\"%s\"\n" % os.environ.get("CASE_FIX_PINS", "0") +
            "APT_SOURCE_FILES=\"$WINBRIDGE_APT_SOURCE_FILES\"\n"
            + HELPERS +
            f'. "{self.section}"\n'
            f"{driver}\n"
        )
        result = subprocess.run(["bash", "-c", script], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0,
                         f"stdout={result.stdout}\\nstderr={result.stderr}")
        commands = self.log.read_text(encoding="utf-8").splitlines() \
            if self.log.exists() else []
        # warn() writes to stderr; the cases assert on the whole report.
        return result.stdout + result.stderr, commands

class RepairCaseTests(InstallerCase):
    """What ensure_wine32 does with each kind of state."""

    def test_ready_wine_is_left_alone(self):
        out, commands = self.run_case(
            "ensure_wine32", payload_present=True, foreign="amd64 i386")
        self.assertIn("32 位 Wine 支持已就绪", out)
        # Reading state is fine; changing it is not.
        self.assertEqual(mutating(commands), [])

    def test_missing_arch_and_package_are_added_and_installed(self):
        out, commands = self.run_case(
            "ensure_wine32", foreign="amd64", candidate="10.0~repack-6")
        self.assertIn("开始补齐", out)
        self.assertIn("dpkg --add-architecture i386", commands)
        self.assertIn("apt-get update", commands)
        self.assertTrue(
            any("apt-get install -y wine32:i386" in line for line in commands),
            commands)

    def test_enabled_arch_skips_adding_it_again(self):
        """i386 already on board: no dpkg/apt round trip, straight to wine32."""
        _out, commands = self.run_case(
            "ensure_wine32", foreign="amd64 i386", candidate="10.0")
        self.assertEqual([line for line in commands
                          if "add-architecture" in line], [])
        self.assertTrue(any("install -y wine32:i386" in line
                            for line in commands), commands)

    def test_apt_is_asked_even_when_the_probe_found_no_candidate(self):
        """The script must not decide for apt that a package is unavailable."""
        out, commands = self.run_case("ensure_wine32", candidate="")
        self.assertTrue([line for line in commands
                         if "install -y wine32" in line], commands)
        self.assertIn("32 位 Wine 支持已补齐", out)

    def test_without_distro_wine_nothing_is_installed(self):
        """A runner-only machine must not get the distro's wine32 pushed on it."""
        out, commands = self.run_case(
            "ensure_wine32", wine_installed=0, candidate="10.0")
        self.assertIn("跳过 32 位补齐", out)
        self.assertEqual([line for line in commands
                          if "install" in line], [])

    def test_check_only_reports_and_does_not_change(self):
        out, commands = self.run_case("report_wine32", foreign="amd64",
                                      candidate="10.0")
        self.assertIn("未启用 i386", out)
        self.assertIn("缺失", out)
        self.assertIn("可补齐: wine32:i386 10.0", out)
        self.assertNotIn("dpkg --add-architecture i386", commands)

    def test_check_reports_an_installed_wine_without_i386(self):
        out, _commands = self.run_case("report_wine32", foreign="amd64 i386",
                                      payload_present=True)
        self.assertIn("已启用 i386", out)
        self.assertIn("已就绪", out)


class InstallerReadonlyTests(unittest.TestCase):
    """--check and --check-wine32 must never ask for a password."""

    def test_read_only_modes_do_not_use_sudo(self):
        text = SCRIPT.read_text(encoding="utf-8")
        block = text.split('elif [ "$(id -u)" -ne 0 ]; then')[0]
        self.assertIn('"$CHECK_ONLY" = "1" ', block)
        self.assertIn('"$WINE32_ONLY" = "1"', block)


class PinnedSourceTests(InstallerCase):
    """A source pinned to amd64 is why wine32 has no candidate version."""

    PINNED = ("deb [arch=amd64] https://mirrors.example/deb trixie main\n"
              "deb https://mirrors.example/deb trixie-security main\n")

    def sources_file(self):
        path = self.root / "sources.list"
        path.write_text(self.PINNED, encoding="utf-8")
        return str(path)

    def test_pinned_source_is_named_after_the_install_fails(self):
        sources = self.sources_file()
        out, commands = self.run_case(
            "ensure_wine32", foreign="amd64 i386", candidate="10.0",
            source_files=sources)
        self.assertTrue([line for line in commands
                         if "install -y wine32" in line], commands)
        self.assertIn("Unable to locate package", out)
        self.assertIn("写死了架构", out)
        self.assertIn("sources.list:1", out)
        self.assertIn("--fix-arch-pins", out)
        self.assertIn("sudo apt install -y wine32:i386", out)
        # without the flag the user's sources stay untouched
        self.assertIn(self.PINNED, Path(sources).read_text(encoding="utf-8"))
        self.assertFalse(Path(sources + ".bak").exists())

    def test_fix_arch_pins_rewrites_the_source_and_installs(self):
        sources = self.sources_file()
        os.environ["CASE_FIX_PINS"] = "1"
        self.addCleanup(os.environ.pop, "CASE_FIX_PINS", None)
        out, commands = self.run_case(
            "ensure_wine32", foreign="amd64 i386", candidate="10.0~repack-6",
            source_files=sources)

        fixed = Path(sources).read_text(encoding="utf-8")
        self.assertIn("deb [arch=amd64,i386] https://mirrors.example/deb"
                      " trixie main", fixed)
        # the unpinned line is left exactly as it was
        self.assertIn("deb https://mirrors.example/deb trixie-security main",
                      fixed)
        self.assertTrue(Path(sources + ".bak").exists())
        self.assertIn("已修正 1 个源文件", out)
        self.assertIn("32 位 Wine 支持已补齐", out)
        attempts = [line for line in commands if "install -y wine32" in line]
        # refused while the sources were pinned, retried after the repair
        self.assertGreaterEqual(len(attempts), 3, commands)

    def test_failed_update_shows_the_broken_source(self):
        sources = self.sources_file()
        os.environ["CASE_UPDATE_FAILS"] = "1"
        self.addCleanup(os.environ.pop, "CASE_UPDATE_FAILS", None)
        out, _commands = self.run_case(
            "ensure_wine32", foreign="amd64 i386", candidate="10.0",
            source_files=sources)
        self.assertIn("apt-get update 失败", out)
        self.assertIn("Failed to fetch", out)


if __name__ == "__main__":
    unittest.main()
