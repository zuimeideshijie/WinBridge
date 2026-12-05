#!/usr/bin/env bash
# Build and install the WinBridge flatpak sandbox runtime.
#
# It is a deliberately tiny flatpak app: the payload is nothing but bash. Its
# only job is to hand Wine the runtime's own graphics stack (Mesa/glvnd/
# Vulkan) while the prefix, the Wine binary and every program stay on the host.
#
# Usage:
#   bash packaging/build-sandbox-runtime.sh            # build + install (user)
#   bash packaging/build-sandbox-runtime.sh --uninstall
#
# Requirements: flatpak, and the org.freedesktop.Platform runtime with its
# Compat.i386 / GL32 extensions (see the checks below).
set -euo pipefail

APP_ID="io.github.zuimeideshijie.WinBridgeRuntime"
ARCH="x86_64"
BASE_RUNTIME="org.freedesktop.Platform"

die() { echo "错误: $*" >&2; exit 1; }

command -v flatpak >/dev/null || die "未安装 flatpak"

if [ "${1:-}" = "--uninstall" ]; then
    flatpak uninstall --user --noninteractive -y "$APP_ID" || true
    echo "已卸载 $APP_ID"
    exit 0
fi

# ---- flathub 源：优先中科大镜像 -----------------------------------------
# 国内直连 dl.flathub.org 经常几十 KB/s，装 runtime + GL32 + Compat.i386 要
# 几百 MB。这里在 install 之前把 flathub 指向中科大镜像：没有源就加上，有
# 官方源就改地址；镜像不可用时临时退回官方源并在结尾说明。
FLATHUB_USTC="https://mirrors.ustc.edu.cn/flathub"
FLATHUB_OFFICIAL="https://dl.flathub.org/repo/"
# 中科大镜像不提供 flathub.flatpakrepo（实测 404），但它的 repo 本体可用；
# 所以先用官方 .flatpakrepo 导入 GPG 密钥，再把地址改到镜像。
FLATHUB_OFFICIAL_REPO="${FLATHUB_OFFICIAL}flathub.flatpakrepo"

flathub_url() {
    flatpak remotes --user --columns=name,url 2>/dev/null \
        | awk '$1 == "flathub" {print $2}' | head -1
}

remote_works() {
    # 能不能真的取到索引（remote-ls 只读、不装东西）
    timeout 90 flatpak remote-ls --user --app "$1" --columns=ref 2>/dev/null \
        | head -1 | grep -q .
}

prepare_flathub() {
    local url
    url="$(flathub_url || true)"

    if [ -z "$url" ]; then
        echo "未配置 flathub 源，先导入官方 GPG 密钥…"
        if flatpak remote-add --user --if-not-exists --from flathub \
                "$FLATHUB_OFFICIAL_REPO"; then
            echo "把 flathub 地址换成中科大镜像: ${FLATHUB_USTC}"
            flatpak remote-modify --user --url="$FLATHUB_USTC" flathub \
                || die "修改 flathub 源地址失败"
        else
            # 官方站完全连不上时才退到无签名验证的镜像源，并说明代价。
            echo "警告: 取不到官方 .flatpakrepo（无法导入密钥），" >&2
            echo "      改用中科大镜像并关闭签名校验（只影响本次安装）" >&2
            flatpak remote-add --user --if-not-exists --no-gpg-verify flathub \
                "$FLATHUB_USTC" || die "添加中科大 flathub 源失败: ${FLATHUB_USTC}"
        fi
    elif ! printf '%s' "$url" | grep -q 'mirrors.ustc.edu.cn'; then
        echo "flathub 源当前是 ${url}，换成中科大镜像: ${FLATHUB_USTC}"
        flatpak remote-modify --user --url="$FLATHUB_USTC" flathub \
            || die "修改 flathub 源地址失败"
    else
        echo "flathub 源已是中科大镜像: ${url}"
    fi

    if remote_works flathub; then
        echo "flathub 源可用: $(flathub_url || true)"
        return 0
    fi
    echo "警告: 中科大镜像取不到索引，临时换回官方源完成本次安装" >&2
    flatpak remote-modify --user --url="$FLATHUB_OFFICIAL" flathub || true
    remote_works flathub \
        || die "flathub 源不可用（中科大与官方都取不到索引），请检查网络后重试"
}

# ---- 运行时与扩展：缺什么装什么 -----------------------------------------
installed_branch() {
    # `flatpak list --columns=ref` prints bare refs: platform/x86_64/25.08
    flatpak list --runtime --columns=ref 2>/dev/null \
        | sed -n "s|^${BASE_RUNTIME}/${ARCH}/||p" | sort -V | tail -1
}

remote_branches() {
    # `flatpak remote-ls --columns=ref` prefixes the kind: runtime/…
    flatpak remote-ls --user --runtime "$1" --columns=ref 2>/dev/null \
        | sed -n "s|^\(runtime/\)\?${BASE_RUNTIME}/${ARCH}/||p" \
        | grep -E '^[0-9]+\.[0-9]+$' | sort -V | uniq
}

pick_branch() {
    # 优先已知稳定的分支，其次取远端最新的纯数字分支
    local available branch
    available="$(remote_branches "$1" || true)"
    [ -n "$available" ] || return 0
    for branch in 25.08 24.08 23.08 22.08; do
        if printf '%s\n' "$available" | grep -qx "$branch"; then
            printf '%s\n' "$branch"
            return 0
        fi
    done
    printf '%s\n' "$available" | tail -1
}

prepare_flathub

BRANCH="$(installed_branch || true)"
if [ -z "$BRANCH" ]; then
    BRANCH="$(pick_branch flathub || true)"
    [ -n "$BRANCH" ] || die "flathub 源里找不到 ${BASE_RUNTIME}，无法自动安装"
    echo "未安装 ${BASE_RUNTIME}，自动安装 ${BASE_RUNTIME}/${ARCH}/${BRANCH}…"
    flatpak install --user --noninteractive -y flathub \
        "${BASE_RUNTIME}/${ARCH}/${BRANCH}" \
        || die "安装 ${BASE_RUNTIME}/${ARCH}/${BRANCH} 失败（源: ${FLATHUB_USTC}）"
    BRANCH="$(installed_branch || true)"
    [ -n "$BRANCH" ] || die "安装后仍找不到 ${BASE_RUNTIME}，请手动检查 flatpak"
fi

for ext in "${BASE_RUNTIME}.Compat.i386" "${BASE_RUNTIME}.GL32.default"; do
    if ! flatpak list --runtime --columns=ref | grep -q "^${ext}/"; then
        echo "缺少 ${ext}（沙箱里的 32 位程序依赖它），自动安装…"
        flatpak install --user --noninteractive -y flathub \
            "${ext}/${ARCH}/${BRANCH}" \
            || die "安装 ${ext}/${ARCH}/${BRANCH} 失败（源: ${FLATHUB_USTC}）"
    fi
done

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
# The repo has to outlive the script: it stays the app's origin, so keep it in
# the user data dir instead of /tmp.
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/winbridge/sandbox-runtime"
REPO="$DATA_DIR/repo"
BUILD="$WORK/build"
rm -rf "$REPO"
mkdir -p "$REPO" "$BUILD/files/lib/GL32" "$BUILD/files/lib/i386-linux-gnu"

cat > "$BUILD/metadata" <<EOF
[Application]
name=${APP_ID}
runtime=${BASE_RUNTIME}/${ARCH}/${BRANCH}
command=bash
EOF

# build-finish writes the [Context] permissions and marks the dir final.
# multiarch is what lets 32-bit Wine run at all; devel/per-app-dev-shm match
# what Bottles needs for the same job.
flatpak build-finish "$BUILD" \
    --command=bash \
    --share=network --share=ipc \
    --socket=x11 --socket=wayland --socket=pulseaudio \
    --device=all \
    --allow=devel --allow=multiarch --allow=per-app-dev-shm >/dev/null

# The two empty dirs above are mount points for the i386/GL32 extensions.
cat >> "$BUILD/metadata" <<EOF

[Extension ${BASE_RUNTIME}.Compat.i386]
directory=lib/i386-linux-gnu
version=${BRANCH}

[Extension ${BASE_RUNTIME}.GL32.default]
directory=lib/GL32
version=${BRANCH}
subdirectories=true
EOF

flatpak build-export "$REPO" "$BUILD" >/dev/null
flatpak build-update-repo "$REPO" >/dev/null

flatpak remote-delete --user --force winbridge-sandbox >/dev/null 2>&1 || true
flatpak remote-add --user --no-gpg-verify winbridge-sandbox "$REPO" >/dev/null
# Reinstalling from scratch keeps this script idempotent: the app holds no
# state, and a leftover install would block `flatpak install` with "already
# installed from remote …".
if flatpak list --app --columns=ref | grep -q "^${APP_ID}/"; then
    flatpak uninstall --user --noninteractive -y "$APP_ID" >/dev/null 2>&1 || \
        flatpak uninstall --noninteractive -y "$APP_ID" >/dev/null 2>&1 || true
fi
flatpak install --user --noninteractive -y winbridge-sandbox "$APP_ID" 2>&1 | tail -3

echo
echo "已安装沙箱运行时: $APP_ID (runtime ${BASE_RUNTIME}/${BRANCH})"
echo "在 WinBridge 新建容器时即可选择「flatpak 沙箱」。"