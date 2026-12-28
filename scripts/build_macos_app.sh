#!/bin/bash
# 构建 Apple Silicon 本机安装包。使用 uv 的独立 CPython 3.12，避免捆绑开发环境。
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
work="$(mktemp -d "$PWD/dist/build-XXXXXX")"
trap 'rm -rf "$work"' EXIT
app="$work/AI Meeting.app"
contents="$app/Contents"
res="$contents/Resources"
runtime="$res/runtime"
mkdir -p "$contents/MacOS" "$runtime/bin" "$runtime/lib"
python="$(uv python find --managed-python --no-project 3.12)"
"$python" -I -c 'import platform, sys; assert platform.machine()=="arm64" and sys.version_info[:2]==(3,12)'
version="$("$python" -c 'import tomllib;print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')"
cp -L "$python" "$runtime/bin/python3.12"
cp macos/bridge.py macos/am "$res/"
chmod 755 "$res/am"
cp -R skills "$res/skills"
"$python" -I scripts/bundle_runtime.py "$contents" "$version"
cp macos/AppIcon.icns "$res/"
cp -R macos/ide-icons "$res/ide-icons"
arch -arm64 swiftc -parse-as-library -O -target arm64-apple-macos13.0 -o "$contents/MacOS/AI Meeting" macos/*.swift
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
"$res/am" --help >/dev/null
archive="AI-Meeting-$version-macOS-arm64.zip"
ditto -c -k --keepParent "$app" "$work/$archive"
if [ -e "dist/AI Meeting.app" ]; then
    mv "dist/AI Meeting.app" "$work/previous.app"
fi
mv "$app" dist/
mv "$work/$archive" dist/
echo "dist/$archive"
