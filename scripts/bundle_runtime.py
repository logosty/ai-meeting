"""仅复制独立解释器的标准库、应用代码和聊天室迁移文件。"""

import plistlib
import shutil
import sys
import sysconfig
from pathlib import Path

contents = Path(sys.argv[1])
version = sys.argv[2]
lib = contents / "Resources/runtime/lib/python3.12"
stdlib = Path(sysconfig.get_path("stdlib"))
shutil.copytree(
    stdlib, lib,
    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc", "idlelib", "tkinter",
                                  "_tkinter*.so", "ensurepip", "venv", "turtledemo", "test"),
)
package = lib / "site-packages/ai_meeting"
shutil.copytree("backend/ai_meeting", package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
shutil.copytree("migrations", package / "migrations")
with (contents / "Info.plist").open("wb") as output:
    plistlib.dump({
        "CFBundleName": "AI Meeting",
        "CFBundleIdentifier": "local.ai-meeting.app",
        "CFBundleVersion": version,
        "CFBundleShortVersionString": version,
        "CFBundleExecutable": "AI Meeting",
        "CFBundlePackageType": "APPL",
        "CFBundleIconFile": "AppIcon",
        "LSMinimumSystemVersion": "13.0",
        "NSHighResolutionCapable": True,
    }, output)
