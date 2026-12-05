"""Tests for the sandbox builder's flathub handling.

Building the sandbox needs org.freedesktop.Platform plus two extensions, a few
hundred MB from flathub. The script must now do that unattended and prefer the
USTC mirror: add flathub when missing, point an official remote at USTC, and
only fall back to the official URL when the mirror is unreachable.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parent.parent
          / "packaging" / "build-sandbox-runtime.sh")
SECTION_START = "# ---- flathub 源"
SECTION_END = 'WORK="$(mktemp -d)"'

STUB = r'''#!/bin/sh
echo "flatpak $*" >> "$STUB_DIR/log"
cmd="$1"; shift
mode=""
case "$cmd" in
    remotes)
        url="$(cat "$STUB_DIR/url" 2>/dev/null || true)"
        [ -n "$url" ] && echo "flathub $url"
        exit 0
        ;;
    remote-add)
        from_file=0
        for a in "$@"; do
            case "$a" in
                --from) from_file=1 ;;
                --no-gpg-verify) [ -n "${STUB_OFFICIAL_BROKEN:-}" ] || true ;;
            esac
        done
        for a in "$@"; do
            case "$a" in -*) ;; *) last="$a" ;; esac
        done
        if [ -n "${STUB_OFFICIAL_BROKEN:-}" ] && [ "$from_file" = "1" ]; then
            exit 1
        fi
        printf '%s\n' "$last" | sed 's|/flathub.flatpakrepo$||' > "$STUB_DIR/url"
        exit 0
        ;;
    remote-modify)
        for a in "$@"; do
            case "$a" in --url=*) printf '%s\n' "${a#--url=}" > "$STUB_DIR/url" ;; esac
        done
        exit 0
        ;;
    remote-ls)
        for a in "$@"; do
            case "$a" in --app|--runtime) mode="$a" ;; esac
        done
        url="$(cat "$STUB_DIR/url" 2>/dev/null || true)"
        if [ "${STUB_USTC_BROKEN:-0}" = "1" ] && printf '%s' "$url" | grep -q ustc; then
            exit 1
        fi
        # remote-ls prefixes the kind (runtime/…, app/…); flatpak list does not.
        if [ "$mode" = "--runtime" ]; then
            printf '%s\n' $STUB_AVAILABLE \
                | sed 's|^|runtime/org.freedesktop.Platform/x86_64/|'
        else
            echo "app/org.example.App/x86_64/stable"
        fi
        exit 0
        ;;
    list)
        cat "$STUB_DIR/installed" 2>/dev/null || true
        exit 0
        ;;
    install)
        for a in "$@"; do
            case "$a" in
                org.freedesktop.Platform/*) printf '%s\n' "$a" >> "$STUB_DIR/installed" ;;
                org.freedesktop.Platform.*/*) printf '%s\n' "$a" >> "$STUB_DIR/installed" ;;
            esac
        done
        exit 0
        ;;
esac
exit 0
'''

HELPERS = """
die() { printf '[sandbox] 错误: %s\\n' "$*" >&2; exit 1; }
"""


class SandboxRemoteTests(unittest.TestCase):
    def setUp(self):
        text = SCRIPT.read_text(encoding="utf-8")
        start = text.index(SECTION_START)
        end = text.index(SECTION_END)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.section = self.root / "section.sh"
        self.section.write_text(text[start:end], encoding="utf-8")

        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "flatpak"
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.state = self.root / "state"
        self.state.mkdir()
        self.log = self.state / "log"
        self.url = self.state / "url"
        self.installed = self.state / "installed"

    def run_section(self, *, url="", installed="", ustc_broken=False,
                    official_broken=False, available="25.08 24.08"):
        if url:
            self.url.write_text(url + "\n", encoding="utf-8")
        if installed:
            self.installed.write_text(installed + "\n", encoding="utf-8")
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "SHELL": "/bin/sh",
            "STUB_DIR": str(self.state),
            "STUB_USTC_BROKEN": "1" if ustc_broken else "0",
            "STUB_OFFICIAL_BROKEN": "1" if official_broken else "",
            "STUB_AVAILABLE": available,
        }
        script = (
            "set -eu\n"
            'BASE_RUNTIME="org.freedesktop.Platform"\n'
            'ARCH="x86_64"\n'
            + HELPERS
            + f'. "{self.section}"\n'
        )
        result = subprocess.run(["bash", "-c", script], env=env,
                                capture_output=True, text=True, timeout=120)
        log = self.log.read_text(encoding="utf-8").splitlines() \
            if self.log.exists() else []
        return result, log

    def calls(self, log, verb):
        return [line for line in log if line.startswith(f"flatpak {verb}")]

    def test_missing_flathub_imports_the_key_then_points_at_ustc(self):
        """USTC serves the repo but not flathub.flatpakrepo (404), so the key
        has to come from the official file before switching the URL."""
        result, log = self.run_section(url="", installed="")
        self.assertEqual(result.returncode, 0, result.stderr)
        adds = self.calls(log, "remote-add")
        self.assertEqual(len(adds), 1, log)
        self.assertIn("--from", adds[0])
        self.assertIn("https://dl.flathub.org/repo/flathub.flatpakrepo",
                      adds[0])
        modifies = self.calls(log, "remote-modify")
        self.assertEqual(len(modifies), 1, log)
        self.assertIn("--url=https://mirrors.ustc.edu.cn/flathub",
                      modifies[0])
        self.assertEqual(self.url.read_text(encoding="utf-8").strip(),
                         "https://mirrors.ustc.edu.cn/flathub")

    def test_offline_official_site_falls_back_to_unsigned_ustc(self):
        result, log = self.run_section(url="", installed="",
                                       official_broken=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        adds = self.calls(log, "remote-add")
        self.assertTrue(any("--no-gpg-verify" in line and
                            "mirrors.ustc.edu.cn" in line for line in adds),
                        log)
        self.assertIn("关闭签名校验", result.stderr)

    def test_official_remote_is_switched_to_ustc(self):
        result, log = self.run_section(
            url="https://dl.flathub.org/repo/", installed="")
        self.assertEqual(result.returncode, 0, result.stderr)
        modifies = self.calls(log, "remote-modify")
        self.assertEqual(len(modifies), 1, log)
        self.assertIn("--url=https://mirrors.ustc.edu.cn/flathub", modifies[0])
        self.assertEqual(self.calls(log, "remote-add"), [])

    def test_ustc_remote_is_left_alone(self):
        result, log = self.run_section(
            url="https://mirrors.ustc.edu.cn/flathub", installed="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(log, "remote-add"), [])
        self.assertEqual(self.calls(log, "remote-modify"), [])

    def test_broken_mirror_falls_back_to_official(self):
        result, log = self.run_section(url="", installed="", ustc_broken=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        modifies = self.calls(log, "remote-modify")
        self.assertTrue(any("--url=https://dl.flathub.org/repo/" in line
                            for line in modifies), log)
        self.assertIn("临时换回官方源", result.stderr)

    def test_base_runtime_is_installed_automatically(self):
        """No runtime installed: the script used to die, it must install now."""
        result, log = self.run_section(url="", installed="")
        self.assertEqual(result.returncode, 0, result.stderr)
        installs = self.calls(log, "install")
        self.assertTrue(installs, log)
        first = installs[0]
        self.assertIn("--user", first)
        self.assertIn("--noninteractive", first)
        self.assertIn("-y", first)
        self.assertIn("flathub org.freedesktop.Platform/x86_64/25.08", first)

    def test_extensions_are_installed_for_the_runtime_branch(self):
        result, log = self.run_section(
            url="", installed="org.freedesktop.Platform/x86_64/25.08")
        self.assertEqual(result.returncode, 0, result.stderr)
        installs = self.calls(log, "install")
        self.assertEqual(len(installs), 2, log)
        for line in installs:
            self.assertIn("--user", line)
            self.assertIn("/x86_64/25.08", line)
        self.assertTrue(any("Compat.i386" in line for line in installs))
        self.assertTrue(any("GL32.default" in line for line in installs))

    def test_present_extensions_are_not_reinstalled(self):
        result, log = self.run_section(
            url="",
            installed="org.freedesktop.Platform/x86_64/25.08\n"
                      "org.freedesktop.Platform.Compat.i386/x86_64/25.08\n"
                      "org.freedesktop.Platform.GL32.default/x86_64/25.08")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(log, "install"), [])

    def test_pick_prefers_a_known_good_branch(self):
        result, log = self.run_section(
            url="", installed="", available="23.08 22.08")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("org.freedesktop.Platform/x86_64/23.08",
                      " ".join(self.calls(log, "install")))

    def test_unknown_but_newer_branch_is_used_as_a_last_resort(self):
        """A branch newer than our list must still be picked, not skipped."""
        result, log = self.run_section(
            url="", installed="", available="24.08 26.08")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("org.freedesktop.Platform/x86_64/24.08",
                      " ".join(self.calls(log, "install")))


if __name__ == "__main__":
    unittest.main()