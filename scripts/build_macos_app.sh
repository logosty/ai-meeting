#!/usr/bin/env bash
set -euo pipefail

# 构建轻量原生 macOS 菜单栏 App（AI Meeting.app）
# 用法：
#   ./scripts/build_macos_app.sh            # 构建到 dist/AI Meeting.app
#   ./scripts/build_macos_app.sh --install  # 构建并安装到 /Applications/AI Meeting.app

INSTALL=false
for arg in "$@"; do
  if [[ "$arg" == "--install" ]]; then
    INSTALL=true
  fi
done

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_NAME="AI Meeting"
BUNDLE_ID="local.ai-meeting.app"
DIST_DIR="${PROJECT_ROOT}/dist"
APP_DIR="${DIST_DIR}/${APP_NAME}.app"
CONTENTS_DIR="${APP_DIR}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"
RES_DIR="${CONTENTS_DIR}/Resources"
TMP_DIR="$(mktemp -d)"

cleanup() {
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

if ! command -v swiftc >/dev/null 2>&1; then
  echo "错误：未找到 swiftc，请先安装 Xcode Command Line Tools (xcode-select --install)。" >&2
  exit 1
fi

# 若尚未构建前端静态产物，自动执行 npm run build
if [[ ! -f "${PROJECT_ROOT}/frontend/dist/index.html" ]]; then
  echo "未检测到 frontend/dist，开始构建前端..."
  (cd "${PROJECT_ROOT}/frontend" && npm run build)
fi

rm -rf "${APP_DIR}"
mkdir -p "${MACOS_DIR}" "${RES_DIR}"

echo "正在生成应用图标..."
BASE_PNG="${TMP_DIR}/icon_1024.png"
ICONSET_DIR="${TMP_DIR}/AppIcon.iconset"
mkdir -p "${ICONSET_DIR}"
swift "${PROJECT_ROOT}/macos/generate_icon.swift" "${BASE_PNG}"

for sz in 16 32 128 256 512; do
  sips -z "${sz}" "${sz}" "${BASE_PNG}" --out "${ICONSET_DIR}/icon_${sz}x${sz}.png" >/dev/null
  double=$((sz * 2))
  sips -z "${double}" "${double}" "${BASE_PNG}" --out "${ICONSET_DIR}/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET_DIR}" -o "${RES_DIR}/AppIcon.icns"

echo "正在编译 ${APP_NAME}.app ..."
swiftc -O \
  -framework AppKit \
  -framework Foundation \
  -framework WebKit \
  -o "${MACOS_DIR}/${APP_NAME}" \
  "${PROJECT_ROOT}/macos/AIMeetingApp.swift"

echo "正在写入 Info.plist ..."
python3 -c '
import plistlib, sys
path, name, bid, root = sys.argv[1:5]
plist = {
    "CFBundleName": name,
    "CFBundleDisplayName": name,
    "CFBundleIdentifier": bid,
    "CFBundleVersion": "2.0.0",
    "CFBundleShortVersionString": "2.0.0",
    "CFBundleExecutable": name,
    "CFBundlePackageType": "APPL",
    "CFBundleIconFile": "AppIcon",
    "LSMinimumSystemVersion": "13.0",
    "NSHighResolutionCapable": True,
    "NSAppTransportSecurity": {
        "NSExceptionDomains": {
            "127.0.0.1": {
                "NSExceptionAllowsInsecureHTTPLoads": True,
                "NSIncludesSubdomains": False,
            },
            "localhost": {
                "NSExceptionAllowsInsecureHTTPLoads": True,
                "NSIncludesSubdomains": False,
            },
        }
    },
    "AIMeetingProjectRoot": root,
}
with open(path, "wb") as f:
    plistlib.dump(plist, f)
' "${CONTENTS_DIR}/Info.plist" "${APP_NAME}" "${BUNDLE_ID}" "${PROJECT_ROOT}"

echo "正在执行本地 ad-hoc 签名..."
codesign --force --deep --sign - "${APP_DIR}" >/dev/null

echo "构建完成：${APP_DIR}"
du -sh "${APP_DIR}"

if [[ "${INSTALL}" == "true" ]]; then
  TARGET="/Applications/${APP_NAME}.app"
  rm -rf "${TARGET}"
  cp -R "${APP_DIR}" "${TARGET}"
  echo "已安装到：${TARGET}"
fi
