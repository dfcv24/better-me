#!/usr/bin/env python3
"""Build a self-contained, zero-Web/zero-Electron native macOS menu bar app `Better Me Edge.app` (and optional `.dmg`).

Compiles `macos/BetterMeEdge.swift` directly with `swiftc`, generates a native `.icns` icon, registers
the `bm://` pairing deep-link scheme, and bundles `src/better_me_edge` + `src/better_me_protocol` inside
`Contents/Resources/edge_src/` for headless IPC execution.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile


BUNDLE_ID = "com.better-me.edge"
APP_NAME = "Better Me Edge.app"
EXECUTABLE_NAME = "BetterMeEdge"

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
    starting: NSColor(calibratedRed: 0.08, green: 0.14, blue: 0.28, alpha: 1.0),
    ending: NSColor(calibratedRed: 0.18, green: 0.34, blue: 0.64, alpha: 1.0)
)!
bgGrad.draw(in: path, angle: -45)

NSColor(calibratedRed: 0.45, green: 0.72, blue: 1.0, alpha: 0.38).setStroke()
path.lineWidth = CGFloat(px) * 0.025
path.stroke()

let cfg = NSImage.SymbolConfiguration(pointSize: CGFloat(px) * 0.46, weight: .semibold)
if let sym = NSImage(systemSymbolName: "brain.head.profile", accessibilityDescription: nil)?.withSymbolConfiguration(cfg) {
    let tinted = NSImage(size: sym.size)
    tinted.lockFocus()
    sym.draw(in: NSRect(origin: .zero, size: sym.size))
    NSColor(calibratedRed: 0.90, green: 0.96, blue: 1.0, alpha: 1.0).set()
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


def _run(cmd: list[str]) -> None:
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {(res.stderr or res.stdout).strip()}")


def _read_edge_version(root: Path) -> str:
    sys.path.insert(0, str(root / "src"))
    try:
        from better_me_edge import __version__

        return str(__version__)
    except Exception:  # noqa: BLE001
        return "0.4.10"


def _build_icns(dest_icns: Path) -> bool:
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
            _run([swiftc, "-swift-version", "5", "-framework", "Cocoa", str(script), "-o", str(bin_path)])
            _run([str(bin_path), str(png_path)])
            png_bytes = png_path.read_bytes()
            if not png_bytes.startswith(b"\x89PNG"):
                return False
            chunk = b"ic10" + struct.pack(">I", len(png_bytes) + 8) + png_bytes
            icns_bytes = b"icns" + struct.pack(">I", len(chunk) + 8) + chunk
            dest_icns.write_bytes(icns_bytes)
            return dest_icns.is_file()
        except (RuntimeError, OSError):
            return False


def build_edge_app(*, project_root: Path, output_dir: Path, sign_identity: str = "-") -> Path:
    root = project_root.expanduser().resolve()
    swift_src = root / "macos" / "BetterMeEdge.swift"
    if not swift_src.is_file():
        raise FileNotFoundError(f"Missing Swift source: {swift_src}")

    output_dir.mkdir(parents=True, exist_ok=True)
    app_bundle = output_dir / APP_NAME
    if app_bundle.exists():
        shutil.rmtree(app_bundle)

    contents = app_bundle / "Contents"
    macos_dir = contents / "MacOS"
    resources_dir = contents / "Resources"
    edge_src_dir = resources_dir / "edge_src"
    macos_dir.mkdir(parents=True, exist_ok=True)
    edge_src_dir.mkdir(parents=True, exist_ok=True)

    # Copy strictly Edge + shared protocol packages (zero Brain/LLM bloat)
    _ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
    shutil.copytree(root / "src" / "better_me_edge", edge_src_dir / "better_me_edge", ignore=_ignore)
    shutil.copytree(root / "src" / "better_me_protocol", edge_src_dir / "better_me_protocol", ignore=_ignore)

    # Compile standalone native Swift AppKit client (zero WebView / zero Electron)
    _run(
        [
            "swiftc",
            "-swift-version",
            "5",
            "-O",
            "-framework",
            "Cocoa",
            "-framework",
            "QuartzCore",
            str(swift_src),
            "-o",
            str(macos_dir / EXECUTABLE_NAME),
        ]
    )

    icns_path = resources_dir / "AppIcon.icns"
    has_icon = _build_icns(icns_path)
    edge_ver = _read_edge_version(root)

    info_plist: dict[str, object] = {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleDisplayName": "Better Me Edge",
        "CFBundleExecutable": EXECUTABLE_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "Better Me Edge",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": edge_ver,
        "CFBundleVersion": "11",
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "CFBundleURLTypes": [
            {
                "CFBundleURLName": "Better Me Pairing Link",
                "CFBundleURLSchemes": ["bm"],
            }
        ],
    }
    if has_icon:
        info_plist["CFBundleIconFile"] = "AppIcon"

    with (contents / "Info.plist").open("wb") as fh:
        plistlib.dump(info_plist, fh)

    sign_cmd = ["codesign", "--force", "--deep", "--sign", sign_identity, "--identifier", BUNDLE_ID]
    if sign_identity != "-":
        sign_cmd.extend(["--options", "runtime", "--timestamp"])
    sign_cmd.append(str(app_bundle))
    _run(sign_cmd)
    return app_bundle


def build_dmg(app_bundle: Path, dmg_path: Path) -> Path:
    if dmg_path.exists():
        dmg_path.unlink()
    with tempfile.TemporaryDirectory(dir="/tmp") as stage:
        stage_dir = Path(stage)
        shutil.copytree(app_bundle, stage_dir / app_bundle.name, symlinks=True)
        os.symlink("/Applications", stage_dir / "Applications")
        _run(
            [
                "hdiutil",
                "create",
                "-volname",
                "Better Me Edge",
                "-srcfolder",
                str(stage_dir),
                "-ov",
                "-format",
                "UDZO",
                str(dmg_path),
            ]
        )
    return dmg_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build native self-contained Better Me Edge.app (and optional .dmg).")
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--output-dir", default=str(Path(__file__).resolve().parent.parent / "dist"))
    parser.add_argument("--sign-identity", default=(os.environ.get("BETTER_ME_SIGN_IDENTITY") or "-").strip() or "-")
    parser.add_argument("--dmg", action="store_true", help="Also package BetterMe-Edge-macos.dmg.")
    args = parser.parse_args()

    out_dir = Path(args.output_dir).expanduser().resolve()
    app = build_edge_app(
        project_root=Path(args.project_root),
        output_dir=out_dir,
        sign_identity=args.sign_identity,
    )
    print(f"Built self-contained native app: {app}")
    if args.dmg:
        dmg = build_dmg(app, out_dir / "BetterMe-Edge-macos.dmg")
        print(f"Built DMG: {dmg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
