"""Cross-platform PyInstaller build driver for Aether Pilot standalone desktop apps."""

from __future__ import annotations

import argparse
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_PKG_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PKG_DIR.parent
for _path_entry in (str(_REPO_ROOT), str(_PKG_DIR)):
    if _path_entry not in sys.path:
        sys.path.insert(0, _path_entry)

from generate_icons import generate_icons  # noqa: E402

from aether_pilot import __version__  # noqa: E402

EXCLUDED_MODULES: list[str] = [
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.Qt3DCore",
    "PySide6.QtMultimedia",
    "PySide6.QtPdf",
    "pytest",
    "ruff",
]

HIDDEN_IMPORTS: list[str] = [
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "mss",
    "pyautogui",
    "pynput.keyboard",
    "pynput.mouse",
    "httpx",
    "websockets",
    "PIL",
    "pydantic",
    "sounddevice",
    "livekit.rtc.apm",
    "livekit.rtc.resources",
]


# The build machine has no screen, where importing pynput fails and nothing of it is collected
LINUX_HIDDEN_IMPORTS: list[str] = [
    "pynput._util.xorg",
    "pynput._util.xorg_keysyms",
    "pynput.keyboard._xorg",
    "pynput.mouse._xorg",
]


def build_pyinstaller_args(
    platform_name: str,
    entry_script: Path,
    assets_dir: Path,
    onefile_linux: bool = True,
) -> list[str]:
    """Build deterministic PyInstaller CLI arguments for Windows, macOS, or Linux."""
    args: list[str] = ["--noconfirm", "--clean"]

    if platform_name == "win32":
        args.extend(
            [
                "--onefile",
                "--windowed",
                "--name",
                "AetherPilot-Windows-x64",
                "--icon",
                str(assets_dir / "icon.ico"),
            ]
        )
    elif platform_name == "darwin":
        args.extend(
            [
                "--onedir",
                "--windowed",
                "--name",
                "AetherPilot",
                "--osx-bundle-identifier",
                "com.dromadi.aetherpilot",
            ]
        )
        icns_path = assets_dir / "icon.icns"
        if icns_path.exists():
            args.extend(["--icon", str(icns_path)])
    else:
        if onefile_linux:
            args.extend(["--onefile", "--name", "AetherPilot-Linux-x86_64"])
        else:
            args.extend(["--onedir", "--name", "AetherPilot"])

    for pkg in ("aether_pilot", "pynput"):
        args.extend(["--collect-submodules", pkg])
    on_linux = platform_name not in ("win32", "darwin")
    for mod in HIDDEN_IMPORTS + (LINUX_HIDDEN_IMPORTS if on_linux else []):
        args.extend(["--hidden-import", mod])
    args.extend(["--collect-data", "livekit.rtc", "--collect-binaries", "livekit.rtc"])
    for mod in EXCLUDED_MODULES:
        args.extend(["--exclude-module", mod])

    args.append(str(entry_script))
    return args


def patch_macos_info_plist(plist_path: Path, version: str = __version__) -> None:
    """Inject Retina HiDPI and macOS privacy usage descriptions into Info.plist."""
    with plist_path.open("rb") as fh:
        plist = plistlib.load(fh)

    plist["CFBundleShortVersionString"] = version
    plist["CFBundleVersion"] = version
    plist["NSHighResolutionCapable"] = True
    plist["NSAccessibilityUsageDescription"] = (
        "Aether Pilot needs Accessibility access to inspect UI controls and perform clicks or typing."
    )
    plist["NSScreenCaptureUsageDescription"] = (
        "Aether Pilot needs Screen Recording access to see your screen and assist with tasks."
    )
    plist["NSMicrophoneUsageDescription"] = (
        "Aether Pilot needs Microphone access to listen to your spoken commands."
    )

    with plist_path.open("wb") as fh:
        plistlib.dump(plist, fh)


def build_macos_dmg(app_path: Path, dmg_path: Path) -> None:
    """Ad-hoc sign AetherPilot.app and pack it into a drag-to-Applications DMG."""
    if not app_path.exists():
        raise FileNotFoundError(f"macOS app bundle not found: {app_path}")

    subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", str(app_path)],
        check=True,
    )

    with tempfile.TemporaryDirectory(prefix="aether-dmg-") as stage_str:
        stage_dir = Path(stage_str)
        shutil.copytree(app_path, stage_dir / app_path.name, symlinks=True)
        (stage_dir / "Applications").symlink_to("/Applications")
        dmg_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "hdiutil",
                "create",
                "-volname",
                "Aether Pilot",
                "-srcfolder",
                str(stage_dir),
                "-ov",
                "-format",
                "UDZO",
                str(dmg_path),
            ],
            check=True,
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build standalone Aether Pilot desktop binary.")
    parser.add_argument(
        "--onedir-linux",
        action="store_true",
        help="Build Linux as --onedir (used by packaging/build_appimage.sh).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the PyInstaller command without executing it.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    pkg_dir = Path(__file__).resolve().parent
    repo_root = pkg_dir.parent
    assets_dir = pkg_dir / "assets"
    entry_script = pkg_dir / "pyinstaller_entry.py"

    if not args.dry_run:
        generate_icons(assets_dir)

    pyinstaller_args = build_pyinstaller_args(
        platform_name=sys.platform,
        entry_script=entry_script,
        assets_dir=assets_dir,
        onefile_linux=not args.onedir_linux,
    )
    py_flags = ["-P"] if sys.version_info >= (3, 11) else []
    spec_dir = repo_root / "build"
    spec_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        *py_flags,
        "-m",
        "PyInstaller",
        "--paths",
        str(repo_root),
        "--specpath",
        str(spec_dir),
        *pyinstaller_args,
    ]
    print("PyInstaller command:", " ".join(cmd))

    if args.dry_run:
        return 0

    subprocess.run(cmd, cwd=str(repo_root), check=True)

    if sys.platform == "darwin":
        app_path = repo_root / "dist" / "AetherPilot.app"
        plist_path = app_path / "Contents" / "Info.plist"
        if plist_path.exists():
            patch_macos_info_plist(plist_path, version=__version__)
        dmg_path = repo_root / "dist" / "AetherPilot-macOS.dmg"
        build_macos_dmg(app_path, dmg_path)
        print(f"Built macOS DMG: {dmg_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
