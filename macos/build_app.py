#!/usr/bin/env python3
"""Build (and optionally install) the lightweight native macOS menu bar shell `Better Me.app`.

Zero Electron, zero external build tools — compiles `macos/BetterMeMenuBar.swift` directly with `swiftc`,
generates a crisp native `.icns` icon, writes Info.plist, and ad-hoc signs with bundle ID `com.better-me.app`.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile


BUNDLE_ID = "com.better-me.app"
APP_NAME = "Better Me.app"
EXECUTABLE_NAME = "BetterMe"
PREFERRED_LOCAL_CERT = "Better Me Local Signer"

_ICON_GEN_SWIFT = r"""
import Cocoa

let outFile = CommandLine.arguments[1]
let px = 1024
let rep = NSBitmapImageRep(
    bitmapDataPlanes: nil,
    pixelsWide: px,
    pixelsHigh: px,
    bitsPerSample: 8,
    samplesPerPixel: 4,
    hasAlpha: true,
    isPlanar: false,
    colorSpaceName: .deviceRGB,
    bytesPerRow: 0,
    bitsPerPixel: 0
)!
rep.size = NSSize(width: px, height: px)
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)

let rect = NSRect(x: 0, y: 0, width: px, height: px)
let inset = CGFloat(px) * 0.06
let cardRect = rect.insetBy(dx: inset, dy: inset)
let radius = CGFloat(px) * 0.22
let path = NSBezierPath(roundedRect: cardRect, xRadius: radius, yRadius: radius)

let bgGrad = NSGradient(
    starting: NSColor(calibratedRed: 0.09, green: 0.12, blue: 0.20, alpha: 1.0),
    ending: NSColor(calibratedRed: 0.16, green: 0.24, blue: 0.42, alpha: 1.0)
)!
bgGrad.draw(in: path, angle: -45)

NSColor(calibratedRed: 0.37, green: 0.63, blue: 1.0, alpha: 0.35).setStroke()
path.lineWidth = CGFloat(px) * 0.025
path.stroke()

let cfg = NSImage.SymbolConfiguration(pointSize: CGFloat(px) * 0.46, weight: .semibold)
if let sym = NSImage(systemSymbolName: "brain.head.profile", accessibilityDescription: nil)?.withSymbolConfiguration(cfg) {
    let tinted = NSImage(size: sym.size)
    tinted.lockFocus()
    sym.draw(in: NSRect(origin: .zero, size: sym.size))
    NSColor(calibratedRed: 0.85, green: 0.94, blue: 1.0, alpha: 1.0).set()
    NSRect(origin: .zero, size: sym.size).fill(using: .sourceAtop)
    tinted.unlockFocus()
    let drawSize = sym.size
    let origin = NSPoint(x: (CGFloat(px) - drawSize.width) / 2.0, y: (CGFloat(px) - drawSize.height) / 2.0)
    tinted.draw(in: NSRect(origin: origin, size: drawSize))
}

NSGraphicsContext.restoreGraphicsState()
if let png = rep.representation(using: .png, properties: [:]) {
    try png.write(to: URL(fileURLWithPath: outFile))
}
"""


def _run(cmd: list[str], *, cwd: Path | None = None) -> None:
    res = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {detail}")


def _build_icns(dest_icns: Path, *, module_cache: Path) -> bool:
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return False
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        tmp_path = Path(tmp)
        script = tmp_path / "gen_icon.swift"
        bin_path = tmp_path / "gen_icon"
        png_path = tmp_path / "icon_1024.png"
        script.write_text(_ICON_GEN_SWIFT, encoding="utf-8")
        try:
            _run(
                [
                    swiftc,
                    "-swift-version",
                    "5",
                    "-module-cache-path",
                    str(module_cache),
                    "-framework",
                    "Cocoa",
                    str(script),
                    "-o",
                    str(bin_path),
                ]
            )
            _run([str(bin_path), str(png_path)])
            png_bytes = png_path.read_bytes()
            if not png_bytes.startswith(b"\x89PNG"):
                return False
            # Standard macOS ICNS container with ic10 (1024x1024 PNG) chunk
            chunk = b"ic10" + struct.pack(">I", len(png_bytes) + 8) + png_bytes
            icns_bytes = b"icns" + struct.pack(">I", len(chunk) + 8) + chunk
            dest_icns.write_bytes(icns_bytes)
            return dest_icns.is_file()
        except (RuntimeError, OSError):
            return False


def _detect_sign_identity(requested: str) -> str:
    """Resolve stable code-signing identity so macOS TCC permissions survive rebuilds."""
    req = (requested or "auto").strip()
    if req and req != "auto":
        return req
    env_id = os.environ.get("BETTER_ME_SIGN_IDENTITY", "").strip()
    if env_id:
        return env_id
    res = subprocess.run(
        ["security", "find-identity", "-v", "-p", "codesigning"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout:
        names = re.findall(r'"([^"]+)"', res.stdout)
        for preferred in (PREFERRED_LOCAL_CERT, "Developer ID Application:", "Apple Development:"):
            for name in names:
                if name == preferred or name.startswith(preferred):
                    return name
    return "-"


def build_app(
    *,
    project_root: Path,
    output_dir: Path,
    sign_identity: str = "auto",
) -> Path:
    root = project_root.expanduser().resolve()
    swift_src = root / "macos" / "BetterMeMenuBar.swift"
    if not swift_src.is_file():
        raise FileNotFoundError(f"Missing Swift source: {swift_src}")

    output_dir.mkdir(parents=True, exist_ok=True)
    app_bundle = output_dir / APP_NAME
    if app_bundle.exists():
        shutil.rmtree(app_bundle)

    contents = app_bundle / "Contents"
    macos_dir = contents / "MacOS"
    resources_dir = contents / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    resources_dir.mkdir(parents=True, exist_ok=True)

    binary_path = macos_dir / EXECUTABLE_NAME
    with tempfile.TemporaryDirectory(prefix="better-me-swift-cache-") as cache_dir:
        module_cache = Path(cache_dir)
        _run(
            [
                "swiftc",
                "-swift-version",
                "5",
                "-O",
                "-module-cache-path",
                str(module_cache),
                "-framework",
                "Cocoa",
                str(swift_src),
                "-o",
                str(binary_path),
            ]
        )

        icns_path = resources_dir / "AppIcon.icns"
        has_icon = _build_icns(icns_path, module_cache=module_cache)

    info_plist = {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleDisplayName": "Better Me",
        "CFBundleExecutable": EXECUTABLE_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "Better Me",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "0.4.10",
        "CFBundleVersion": "14",
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "BetterMeProjectRoot": str(root),
    }
    if has_icon:
        info_plist["CFBundleIconFile"] = "AppIcon"

    with (contents / "Info.plist").open("wb") as fh:
        plistlib.dump(info_plist, fh)

    resolved_sign = _detect_sign_identity(sign_identity)
    _run(
        [
            "codesign",
            "--force",
            "--deep",
            "--sign",
            resolved_sign,
            "--identifier",
            BUNDLE_ID,
            str(app_bundle),
        ]
    )
    if resolved_sign == "-":
        print(
            "Signed with: ad-hoc ('-'). Tip: create a local Code Signing cert named "
            f"'{PREFERRED_LOCAL_CERT}' in Keychain Access so macOS Full Disk Access survives rebuilds."
        )
    else:
        print(f"Signed with: {resolved_sign}")
    return app_bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="Build lightweight native macOS Better Me.app menu bar shell.")
    parser.add_argument(
        "--project-root",
        default=str(Path(__file__).resolve().parent.parent),
        help="Better Me repository root path embedded in Info.plist.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent.parent / "dist"),
        help="Directory where Better Me.app will be created.",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Copy built Better Me.app to /Applications/Better Me.app.",
    )
    parser.add_argument(
        "--sign-identity",
        default="auto",
        help="macOS codesign identity (default 'auto': prefers 'Better Me Local Signer' / Developer ID, else '-').",
    )
    args = parser.parse_args()

    built = build_app(
        project_root=Path(args.project_root),
        output_dir=Path(args.output_dir),
        sign_identity=args.sign_identity,
    )
    print(f"Built: {built}")

    if args.install:
        apps_dir = Path("/Applications")
        dest = apps_dir / APP_NAME
        staging = apps_dir / f".{APP_NAME}.staging.{os.getpid()}"
        backup = apps_dir / f".{APP_NAME}.backup.{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        if backup.exists():
            shutil.rmtree(backup)
        shutil.copytree(built, staging, symlinks=True)
        try:
            if dest.exists():
                os.replace(dest, backup)
            os.replace(staging, dest)
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
        except Exception:
            if not dest.exists() and backup.exists():
                os.replace(backup, dest)
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        print(f"Installed: {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
