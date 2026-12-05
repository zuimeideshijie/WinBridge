#!/bin/sh
# WinBridge APT installer.
#
# Usage:
#   sudo bash install.sh
#   sudo bash install.sh --base https://example.com/winbridge/
#
# The script is safe to run again: it rewrites the source file, refreshes the
# index, installs/upgrades winbridge and verifies the installed version.
set -eu

# Every base mirrors the same `apt-repo` branch. Gitee is the default source;
# if it is unreachable the same files are tried through the GitHub mirror chain
# (gh-proxy prefixes, same list WinBridge uses for downloads). The script picks
# the first base that serves the root `Packages` (flat archive), so one slow
# mirror does not block users.
GITHUB_RAW="https://raw.githubusercontent.com/zuimeideshijie/WinBridge/apt-repo/"
DEFAULT_BASES="
https://gitee.com/zuimeideshijie/WinBidge/raw/apt-repo/
https://gh-proxy.org/$GITHUB_RAW
https://v6.gh-proxy.org/$GITHUB_RAW
https://gh-proxy.com/$GITHUB_RAW
https://ghproxy.net/$GITHUB_RAW
$GITHUB_RAW
"
BASE_URL="${WINBRIDGE_APT_BASE:-}"
BASE_URL="${BASE_URL%/}"
CHECK_ONLY="${CHECK_ONLY:-0}"
WINE32="${WINBRIDGE_WINE32:-1}"
WINE32_ONLY="${WINE32_ONLY:-0}"
FIX_ARCH_PINS="${WINBRIDGE_FIX_ARCH_PINS:-0}"
APT_SOURCE_FILES="${WINBRIDGE_APT_SOURCE_FILES:-}"
SOURCE_FILE=/etc/apt/sources.list.d/winbridge.list
KEYRING=/usr/share/keyrings/winbridge-archive-keyring.gpg

usage() {
    cat <<EOF
用法: sudo bash install.sh [--base URL]

  --base URL       使用自定义 APT 源根地址（默认 Gitee，失败再试 GitHub 镜像链）
  --check          只探测各镜像是否已同步，打印可用源后退出（不安装）
  --check-wine32   只检查 32 位 Wine 支持（i386 架构与 wine32），打印结果后退出
  --no-wine32      安装时跳过 32 位 Wine 检查与补齐
  --fix-arch-pins  补齐 wine32 时，把写死架构（不含 i386）的源一并修正
                   （原文件备份为 *.bak）
  -h, --help       显示帮助
EOF
}

log()  { printf '[WinBridge] %s\n' "$*"; }
warn() { printf '[WinBridge] 警告: %s\n' "$*" >&2; }
die()  { printf '[WinBridge] 错误: %s\n' "$*" >&2; exit 1; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --base)
            [ "$#" -ge 2 ] || die "--base 缺少 URL"
            BASE_URL="${2%/}"
            shift 2
            ;;
        --check)
            CHECK_ONLY=1
            shift
            ;;
        --check-wine32)
            WINE32_ONLY=1
            shift
            ;;
        --no-wine32)
            WINE32=0
            shift
            ;;
        --fix-arch-pins)
            FIX_ARCH_PINS=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "未知参数: $1"
            ;;
    esac
done

# ---- environment ---------------------------------------------------------
[ "$(uname -s)" = "Linux" ] || die "只支持 Linux"

if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    case "${ID:-} ${ID_LIKE:-}" in
        *debian*|*ubuntu*) ;;
        *) warn "当前发行版不是 Debian/Ubuntu 系，仍将尝试使用 apt" ;;
    esac
fi

command -v apt-get >/dev/null 2>&1 || die "找不到 apt-get，当前系统不是 deb 系"
command -v dpkg >/dev/null 2>&1 || die "找不到 dpkg"
command -v dpkg-query >/dev/null 2>&1 || die "找不到 dpkg-query"

if command -v curl >/dev/null 2>&1; then
    HTTP=curl
elif command -v wget >/dev/null 2>&1; then
    HTTP=wget
else
    die "需要 curl 或 wget 下载仓库文件"
fi

ARCH=$(dpkg --print-architecture)
case "$ARCH" in
    amd64|i386) ;;
    *) die "当前仓库只提供 amd64/i386 索引，检测到 $ARCH" ;;
esac

# 只读检查不要索要密码：--check 与 --check-wine32 全程只读状态，
# 真正会改系统的路径才走 sudo 授权。
if [ "$CHECK_ONLY" = "1" ] || [ "$WINE32_ONLY" = "1" ]; then
    SUDO=
elif [ "$(id -u)" -ne 0 ]; then
    command -v sudo >/dev/null 2>&1 || die "需要 root 或 sudo 权限"
    sudo -v || die "sudo 授权失败"
    SUDO=sudo
else
    SUDO=
fi

AVAIL_KB=$(df -Pk /usr 2>/dev/null | awk 'NR==2 {print $4}')
if [ -n "${AVAIL_KB:-}" ] && [ "$AVAIL_KB" -lt 51200 ]; then
    warn "/usr 可用空间不足 50MB，安装可能失败"
fi

TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT HUP INT TERM

download() {
    if [ "$HTTP" = "curl" ]; then
        curl -fsSL --connect-timeout 10 --max-time 60 "$1" -o "$2"
    else
        wget -q -T 30 -O "$2" "$1"
    fi
}

# ---- 32 位 Wine 支持 ----------------------------------------------------
# Debian/Ubuntu 把 Wine 拆成 wine64 与 wine32:i386 两半。只装前者时 win64 容器
# 照样能建、64 位程序照跑，但任何 32 位负载（.NET 4.8、VC++ 安装器、DirectX 的
# 32 位文件、32 位老游戏）都在 syswow64 里崩：
#   wine: failed to load L"\\??\\C:\windows\syswow64\ntdll.dll
#   error c0000135
# 所以这里检查 i386 架构与 wine32，缺就补上。
I386_PAYLOAD_DIRS="${WINBRIDGE_I386_PAYLOAD_DIRS:-
/usr/lib/i386-linux-gnu/wine/i386-windows
/usr/lib32/wine/i386-windows
/usr/lib/wine/i386-windows
}"

has_i386_arch() {
    dpkg --print-foreign-architectures 2>/dev/null | grep -qx i386
}

i386_payload_dir() {
    for dir in $I386_PAYLOAD_DIRS; do
        if [ -f "${dir}/ntdll.dll" ]; then
            printf '%s\n' "$dir"
            return 0
        fi
    done
    return 1
}

distro_wine_installed() {
    local package
    for package in wine64 wine wine32; do
        if dpkg-query -W -f='${Status}' "$package" 2>/dev/null \
                | grep -q 'install ok installed'; then
            return 0
        fi
    done
    return 1
}

wine32_candidate() {
    # Print the apt candidate version for the 32-bit half, "" when none.
    local package version
    for package in wine32:i386 wine32; do
        version=$(apt-cache policy "$package" 2>/dev/null \
            | sed -n 's/^  Candidate: //p' | head -n 1)
        case "$version" in
            ""|none|N/A|"(none)") ;;
            *) printf '%s %s\n' "$package" "$version"; return 0 ;;
        esac
    done
    # Non-zero means "no source has it", which callers turn into the hint.
    return 1
}

apt_source_files() {
    # Files to inspect for hard-coded architectures. The env override exists
    # so the behaviour can be tested without touching /etc.
    if [ -n "$APT_SOURCE_FILES" ]; then
        printf '%s\n' "$APT_SOURCE_FILES" | tr ' ' '\n'
        return 0
    fi
    [ -f /etc/apt/sources.list ] && printf '%s\n' /etc/apt/sources.list
    if [ -d /etc/apt/sources.list.d ]; then
        ls /etc/apt/sources.list.d/*.list \
           /etc/apt/sources.list.d/*.sources 2>/dev/null || true
    fi
    return 0
}

arch_pinned_lines() {
    # "file:line" for every source entry that lists architectures but omits
    # i386: apt then never downloads the 32-bit index and wine32 has no
    # candidate version, which looks like "源里没有 wine32".
    local file
    for file in $(apt_source_files); do
        [ -r "$file" ] || continue
        grep -nE '^[[:space:]]*(deb|deb-src)[[:space:]]+\[[^]]*arch=' "$file" \
            2>/dev/null | grep -v i386 | sed "s|^|${file}:|" || true
        grep -nE '^[[:space:]]*Architectures:' "$file" 2>/dev/null \
            | grep -v i386 | sed "s|^|${file}:|" || true
    done
    return 0
}

fix_arch_pins() {
    # Add i386 to the pinned sources, keeping a backup next to each file.
    local file fixed=0
    for file in $(arch_pinned_lines | cut -d: -f1 | sort -u); do
        [ -w "$file" ] || [ -n "$SUDO" ] || continue
        log "修正源: $file"
        PIN_SED='/i386/! s/\[arch=([a-z0-9,]+)\]/[arch=\1,i386]/'
        # deb822 keeps the architectures on its own key instead.
        KEY_SED='/^Architectures:/ {/i386/! s/$/ i386/}'
        $SUDO sed -i.bak -E -e "$PIN_SED" -e "$KEY_SED" "$file" \
            || { warn "修正 $file 失败"; continue; }
        fixed=$((fixed + 1))
    done
    [ "$fixed" -gt 0 ] && log "已修正 $fixed 个源文件（备份为 *.bak）"
    return 0
}

run_apt_update() {
    # apt-get update prints the broken repository on stdout/stderr; without
    # it a failed refresh is indistinguishable from "the source has no wine32".
    local output
    if output=$($SUDO apt-get update 2>&1); then
        return 0
    fi
    warn "apt-get update 失败，相关报错："
    printf '%s\n' "$output" | grep -E '^(E|W):' | tail -n 8 \
        | sed 's/^/[WinBridge]   /' >&2
    return 1
}

report_wine32() {
    # One status block for both --check and --check-wine32.
    local dir found
    dir=$(i386_payload_dir || true)
    found="${dir:-}"
    log "32 位架构 (dpkg): $(has_i386_arch && printf '已启用 i386' || printf '未启用 i386')"
    if [ -n "$found" ]; then
        log "32 位 Wine 组件: 已就绪（$found/ntdll.dll）"
    else
        log "32 位 Wine 组件: 缺失（找不到 i386-windows/ntdll.dll）"
    fi
    if distro_wine_installed; then
        log "系统 Wine: 已安装"
        if [ -z "$found" ]; then
            log "可补齐: $(wine32_candidate || printf '源里没有 wine32')"
        fi
    else
        log "系统 Wine: 未安装（用 WinBridge 下载的运行时时可忽略本项）"
    fi
}

try_install_wine32() {
    # Ask apt itself. Probing `apt-cache policy` first looks tidy but turns a
    # transiently failed index refresh into "源里没有 wine32", which is a lie:
    # apt is the only one that knows whether the package can be installed.
    local package="$1" output
    log "安装 $package..."
    if output=$($SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y \
            "$package" 2>&1); then
        return 0
    fi
    printf '%s\n' "$output" | grep -E '^(E|W):' | tail -n 6 \
        | sed 's/^/[WinBridge]   /' >&2
    return 1
}

explain_wine32_failure() {
    # Everything worth showing after apt really refused.
    local pinned candidate
    pinned=$(arch_pinned_lines || true)
    if [ -n "$pinned" ]; then
        warn "以下 APT 源写死了架构且不含 i386，apt 不会下载 32 位索引："
        printf '%s\n' "$pinned" | sed 's/^/[WinBridge]   /' >&2
        if [ "$FIX_ARCH_PINS" = "1" ]; then
            fix_arch_pins
            log "再次刷新 APT 索引..."
            run_apt_update || true
            return 0
        fi
        warn "可加 --fix-arch-pins 自动补上 i386（原文件备份为 *.bak）"
    fi
    candidate=$(wine32_candidate || true)
    if [ -n "$candidate" ]; then
        log "apt 看到的候选版本: $candidate"
    else
        warn "apt-cache 也查不到 wine32 候选版本，多半是当前镜像没同步 i386"
        warn "换官方级镜像（如 mirrors.ustc.edu.cn / tuna）后重试最省事"
    fi
    warn "手动执行：sudo apt install -y wine32:i386"
    warn "或改用自带 32 位的 Wine 运行时（工具 → Wine 版本管理）"
    return 1
}

ensure_wine32() {
    # Enable i386, install wine32, then verify the payload really landed.
    local dir
    dir=$(i386_payload_dir || true)
    if [ -n "$dir" ]; then
        log "32 位 Wine 支持已就绪（$dir）"
        if ! has_i386_arch; then
            warn "已有 32 位组件但 dpkg 未启用 i386 架构，通常无害"
        fi
        return 0
    fi
    if ! distro_wine_installed; then
        log "未检测到系统 Wine（wine64/wine），跳过 32 位补齐"
        log "如果容器用的是 WinBridge 下载的运行时，请改用自带 32 位的版本"
        return 0
    fi
    log "检测到系统 Wine 缺少 32 位组件，开始补齐..."

    if ! has_i386_arch; then
        log "启用 i386 架构: dpkg --add-architecture i386"
        $SUDO dpkg --add-architecture i386 \
            || { warn "dpkg --add-architecture i386 失败，跳过 32 位补齐"; return 0; }
    fi

    log "刷新 APT 索引..."
    run_apt_update || warn "索引刷新有报错，仍继续尝试安装 wine32"

    if try_install_wine32 wine32:i386; then
        :
    elif try_install_wine32 wine32; then
        :
    else
        # With --fix-arch-pins the sources get repaired once, then we try
        # again before giving up.
        if [ "$FIX_ARCH_PINS" = "1" ] && explain_wine32_failure; then
            if try_install_wine32 wine32:i386 || try_install_wine32 wine32; then
                :
            else
                warn "修正源之后仍装不上 wine32"
                return 0
            fi
        else
            explain_wine32_failure || true
            return 0
        fi
    fi

    dir=$(i386_payload_dir || true)
    if [ -n "$dir" ]; then
        log "32 位 Wine 支持已补齐（$dir）"
    else
        warn "wine32 已安装但仍未找到 i386-windows/ntdll.dll，请检查 Wine 版本"
    fi
    return 0
}

if [ "$WINE32_ONLY" = "1" ]; then
    report_wine32
    exit 0
fi

if [ "$CHECK_ONLY" = "1" ]; then
    report_wine32
fi

# Flat archive: <base>/Packages is the only index we depend on. A dists-style
# repo needs Release, and every mirror caches each path separately — a stale
# Release next to a fresh Packages makes apt abort with "Hash 校验和不符".
if [ -n "$BASE_URL" ]; then
    CANDIDATES="$BASE_URL"
else
    CANDIDATES="$DEFAULT_BASES"
fi

CHOSEN=""
for candidate in $CANDIDATES; do
    candidate="${candidate%/}"
    log "检查源: $candidate"
    if download "$candidate/Packages" "$TMP_DIR/Packages" 2>/dev/null \
            && grep -q '^Package: winbridge' "$TMP_DIR/Packages"; then
        CHOSEN="$candidate"
        break
    fi
    warn "该源暂不可用（可能还没同步），尝试下一个"
done

[ -n "$CHOSEN" ] || die "所有源都还没有可用的 Packages 索引。
可能是刚发布、镜像仍在同步（通常几分钟到一小时）。请稍后重试，
或用 --base 指定一个自建源地址。"
BASE_URL="$CHOSEN"
log "使用源: $BASE_URL"
if [ "$CHECK_ONLY" = "1" ]; then
    log "检测结果: $BASE_URL （索引含 $(grep -c '^Package: winbridge' "$TMP_DIR/Packages") 个 winbridge 条目）"
    exit 0
fi

OLD_VERSION=$(dpkg-query -W -f='${Version}' winbridge 2>/dev/null || true)
if [ -n "$OLD_VERSION" ]; then
    log "检测到已安装版本: $OLD_VERSION"
else
    log "未检测到已安装的 winbridge"
fi

# ---- source + optional signature ----------------------------------------
SIGNED=0
if download "$BASE_URL/public.key" "$TMP_DIR/public.key" 2>/dev/null \
        && [ -s "$TMP_DIR/public.key" ] \
        && grep -q 'BEGIN PGP PUBLIC KEY BLOCK' "$TMP_DIR/public.key"; then
    if command -v gpg >/dev/null 2>&1; then
        log "检测到签名公钥，使用 signed-by 源"
        gpg --batch --yes --dearmor < "$TMP_DIR/public.key" \
            > "$TMP_DIR/keyring.gpg" \
            || die "GPG 公钥解析失败"
        $SUDO install -d -m 0755 "$(dirname "$KEYRING")"
        $SUDO install -m 0644 "$TMP_DIR/keyring.gpg" "$KEYRING"
        SIGNED=1
    else
        warn "仓库提供了 public.key，但系统没有 gpg，暂用 trusted=yes"
        warn "建议安装 gnupg 后重新运行本脚本"
    fi
else
    warn "仓库当前未提供 public.key，使用 trusted=yes（仅测试源）"
fi

if [ "$SIGNED" -eq 1 ]; then
    SOURCE_LINE="deb [signed-by=$KEYRING] $BASE_URL ./"
else
    SOURCE_LINE="deb [trusted=yes] $BASE_URL ./"
fi

printf '%s\n' "$SOURCE_LINE" | $SUDO tee "$SOURCE_FILE" >/dev/null
log "已写入源: $SOURCE_FILE"

# Drop this source's cached lists first: a list poisoned by an older
# Release/Packages pair would otherwise be reused even after the repo changed.
$SUDO find /var/lib/apt/lists -maxdepth 1 -name '*winbridge*' -delete 2>/dev/null || true

# Only refresh this source; unrelated third-party repos should not break the
# installer.
log "更新 APT 索引..."
INDEX_OK=1
if ! $SUDO apt-get update \
        -o Dir::Etc::sourcelist="$SOURCE_FILE" \
        -o Dir::Etc::sourceparts="-" \
        -o APT::Get::List-Cleanup="0" \
        -o Acquire::http::No-Cache=true \
        -o Acquire::https::No-Cache=true; then
    INDEX_OK=0
    warn "APT 索引刷新失败（镜像端的 Release/Packages 可能还没同步）"
fi

# ---- install -------------------------------------------------------------
if [ "$INDEX_OK" = "1" ]; then
    log "安装/升级 winbridge..."
    if ! $SUDO env DEBIAN_FRONTEND=noninteractive \
            apt-get install -y winbridge; then
        warn "apt 安装失败，改用直接下载 deb"
        INDEX_OK=0
    fi
fi

if [ "$INDEX_OK" = "0" ]; then
    # Bypass the repository index entirely: read Filename from the flat
    # Packages we already downloaded and hand the .deb straight to apt. A
    # local .deb is never checked against Release, so a stale Release on any
    # mirror cannot block the install.
    # Packages is ordered oldest-first, so pick the highest version instead of
    # the first stanza (that would install 1.2.0).
    DEB_REL=$(awk '
        /^Package: /  { pkg = $2 }
        /^Version: /  { ver = $2 }
        /^Filename: / { if (pkg == "winbridge") print ver " " $2 }
    ' "$TMP_DIR/Packages" | sort -V | tail -n 1 | awk '{print $2}')
    [ -n "$DEB_REL" ] || die "Packages 里没有 winbridge 的 Filename 字段"
    DEB_FILE="$TMP_DIR/winbridge.deb"
    log "直接下载: $BASE_URL/$DEB_REL"
    download "$BASE_URL/$DEB_REL" "$DEB_FILE" \
        || die "无法下载 $BASE_URL/$DEB_REL"
    dpkg-deb -I "$DEB_FILE" >/dev/null 2>&1 \
        || die "下载到的文件不是有效的 deb 包"
    log "安装本地 deb（跳过索引校验）..."
    $SUDO env DEBIAN_FRONTEND=noninteractive \
        apt-get install -y "$DEB_FILE" \
        || die "安装 $DEB_FILE 失败"
fi

# ---- verify --------------------------------------------------------------
STATUS=$(dpkg-query -W -f='${Status}' winbridge 2>/dev/null || true)
VERSION=$(dpkg-query -W -f='${Version}' winbridge 2>/dev/null || true)
[ "$STATUS" = "install ok installed" ] || die "安装后状态异常: ${STATUS:-未知}"
[ -n "$VERSION" ] || die "无法读取已安装版本"
[ -x /usr/bin/winbridge ] || die "缺少 /usr/bin/winbridge"
[ -f /usr/lib/winbridge/main.py ] || die "缺少 /usr/lib/winbridge/main.py"

CODE_VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' \
    /usr/lib/winbridge/winbridge/__init__.py 2>/dev/null | head -n 1)
[ -n "$CODE_VERSION" ] || die "无法读取安装版代码版本"
if [ "$CODE_VERSION" != "$VERSION" ]; then
    warn "deb 版本 $VERSION 与代码版本 $CODE_VERSION 不一致"
fi

log "安装完成: winbridge $VERSION"
log "源: $BASE_URL"
log "启动命令: winbridge"

if [ "$WINE32" = "1" ]; then
    ensure_wine32
else
    log "已按 --no-wine32 跳过 32 位 Wine 检查"
fi