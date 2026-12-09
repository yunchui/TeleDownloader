#!/bin/bash
# 一键构建 fpk 安装包(在开发机上执行,fnpack 需可用;--docker 时还需 docker buildx)。
#
# 用法:
#   ./scripts/build-fpk.sh            # 仅打包 fpk(镜像可由 NAS 安装时自动构建)
#   ./scripts/build-fpk.sh --docker   # 同时构建 linux/amd64 镜像 tar(用于 NAS 导入)
#
# fnpack 下载:https://developer.fnnas.com/docs/cli/fnpack/
set -euo pipefail

cd "$(dirname "$0")/.."
VERSION=$(grep '^version' manifest | awk -F= '{print $2}' | xargs)
IMAGE="teledownloader:${VERSION}"

if [[ "${1:-}" == "--docker" ]]; then
    echo ">>> 构建多架构镜像 ${IMAGE} (linux/amd64, fnOS 为 x86_64)"
    docker buildx build --platform linux/amd64 -t "${IMAGE}" --output type=docker,dest="teledownloader-${VERSION}-amd64.tar" .
    echo ">>> 镜像包: teledownloader-${VERSION}-amd64.tar"
    echo "    上传到 NAS 后执行: docker load -i teledownloader-${VERSION}-amd64.tar"
fi

# 图标缺失时自动生成(需要 python3,纯标准库)
if [[ ! -f ICON.PNG || ! -f ICON_256.PNG ]]; then
    echo ">>> 生成应用图标"
    python3 scripts/generate_icons.py
fi

if ! command -v fnpack >/dev/null 2>&1; then
    echo "错误: 未找到 fnpack。请从 https://developer.fnnas.com/docs/cli/fnpack/ 下载," >&2
    echo "      chmod +x 后移入 /usr/local/bin(或 ~/.local/bin 并加入 PATH)。" >&2
    exit 1
fi

# fpk 除元数据外还携带构建上下文(src/static/Dockerfile),
# fnOS 安装时若本地无镜像,compose 的 build: 会自动构建。
# staging 目录避免把 .venv / data 等塞进安装包。
STAGE="$PWD/build-staging"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp manifest ICON.PNG ICON_256.PNG "$STAGE"/
cp -R app cmd config wizard "$STAGE"/
cp Dockerfile requirements.txt "$STAGE/app/docker/"
cp -R src static "$STAGE/app/docker/"
find "$STAGE" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

echo ">>> fnpack build"
(cd "$STAGE" && fnpack build)

FPK=$(ls "$STAGE"/*.fpk 2>/dev/null | head -1 || true)
if [[ -n "$FPK" && -f "$FPK" ]]; then
    # -X 不拷贝扩展属性,避免跨目录复制报 Operation not permitted
    cp -X "$FPK" "tele-downloader_${VERSION}.fpk"
    rm -rf "$STAGE"
    echo ">>> 完成: tele-downloader_${VERSION}.fpk"
    echo "    安装: fnOS 桌面 → 应用中心 → 右上角设置 → 手动安装应用"
else
    echo ">>> 未找到 .fpk 产物,请检查上方 fnpack 输出" >&2
    exit 1
fi
