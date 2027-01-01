#!/usr/bin/env python3
"""Build a self-contained, zero-Brain-dependency macOS menu bar app `Better Me Edge.app` (and optional `.dmg`).

Bundles `src/better_me_edge` + `src/better_me_protocol` directly inside `Contents/Resources/edge_src/`
so users can drag `Better Me Edge.app` into /Applications and delete the download folder freely.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile


BUNDLE_ID = "com.better-me.edge"
APP_NAME = "Better Me Edge.app"
EXECUTABLE_NAME = "BetterMeEdge"

_EDGE_MENUBAR_SWIFT = r"""
import Cocoa
import Foundation

final class EdgeAppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var process: Process?
    private var signalSources: [DispatchSourceSignal] = []
    private let uiPort = 8791
    private var isIntentionalStop = false
    private var activeRuntimePath: String? = nil
    private var lastLaunchTime: Date = Date.distantPast
    private var failedRuntimePaths: Set<String> = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let bundleId = Bundle.main.bundleIdentifier {
            let me = ProcessInfo.processInfo.processIdentifier
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)
                .filter { $0.processIdentifier != me }
            if !others.isEmpty {
                openDashboard()
                NSApp.terminate(nil)
                return
            }
        }
        installSignalHandlers()
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let btn = statusItem.button {
            btn.image = NSImage(systemSymbolName: "antenna.radiowaves.left.and.right", accessibilityDescription: "Better Me Edge")
        }
        buildMenu()
        startEdgeProcess()
    }

    private func installSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        for sig in [SIGTERM, SIGINT] {
            let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            src.setEventHandler { [weak self] in
                self?.stopEdgeProcess()
                NSApp.terminate(nil)
            }
            src.resume()
            signalSources.append(src)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopEdgeProcess()
    }

    private func buildMenu() {
        let menu = NSMenu()
        menu.addItem(NSMenuItem(title: "打开 Better Me Edge 面板…", action: #selector(openDashboard), keyEquivalent: "o"))
        menu.addItem(NSMenuItem(title: "授予完全磁盘访问权限（微信）…", action: #selector(openFullDiskAccess), keyEquivalent: ""))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "重启 Edge 采集伴侣", action: #selector(restartEdge), keyEquivalent: "r"))
        menu.addItem(NSMenuItem(title: "退出 Better Me Edge", action: #selector(quitApp), keyEquivalent: "q"))
        statusItem.menu = menu
    }

    private func resolvePython() -> String {
        let candidates = [
            Bundle.main.resourcePath.map { "\($0)/venv/bin/python3" },
            "/opt/homebrew/bin/python3.12",
            "/usr/local/bin/python3.12",
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ].compactMap { $0 }
        for c in candidates {
            if FileManager.default.isExecutableFile(atPath: c) {
                return c
            }
        }
        return "/usr/bin/python3"
    }

    private func parseVersionTuple(_ raw: String) -> [Int] {
        var clean = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if clean.hasPrefix("v") || clean.hasPrefix("V") {
            clean = String(clean.dropFirst())
        }
        let core = clean.split(separator: "-", maxSplits: 1).first.map(String.init) ?? clean
        let nums = core.split(separator: ".").compactMap { Int($0) }
        return nums.isEmpty ? [0] : nums
    }

    private func isNewerVersion(_ candidate: String, than baseline: String) -> Bool {
        let a = parseVersionTuple(candidate)
        let b = parseVersionTuple(baseline)
        let n = max(a.count, b.count)
        for i in 0..<n {
            let av = i < a.count ? a[i] : 0
            let bv = i < b.count ? b[i] : 0
            if av != bv { return av > bv }
        }
        return false
    }

    private func resolveActiveRuntimePath(bundledSrcDir: String) -> String? {
        let bundledVer = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "0.0.0"
        let envHome = ProcessInfo.processInfo.environment["BETTER_ME_EDGE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let edgeHome = envHome.isEmpty ? "\(NSHomeDirectory())/.better-me-edge" : envHome
        let ptrPath = "\(edgeHome)/runtime/active.json"
        guard let data = FileManager.default.contents(atPath: ptrPath),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let ver = obj["version"] as? String,
              let rpath = obj["path"] as? String,
              !rpath.isEmpty,
              !failedRuntimePaths.contains(rpath) else {
            return nil
        }
        let initFile = "\(rpath)/better_me_edge/__init__.py"
        guard FileManager.default.fileExists(atPath: initFile) else { return nil }
        guard isNewerVersion(ver, than: bundledVer) else { return nil }
        return rpath
    }

    private func clearBrokenRuntimePointer() {
        let envHome = ProcessInfo.processInfo.environment["BETTER_ME_EDGE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let edgeHome = envHome.isEmpty ? "\(NSHomeDirectory())/.better-me-edge" : envHome
        let ptrPath = "\(edgeHome)/runtime/active.json"
        try? FileManager.default.removeItem(atPath: ptrPath)
    }

    private func startEdgeProcess() {
        stopEdgeProcess()
        guard let resDir = Bundle.main.resourcePath else { return }
        let bundledSrcDir = "\(resDir)/edge_src"
        let hotPath = resolveActiveRuntimePath(bundledSrcDir: bundledSrcDir)
        activeRuntimePath = hotPath
        let pythonPath = hotPath != nil ? "\(hotPath!):\(bundledSrcDir)" : bundledSrcDir

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: resolvePython())
        proc.arguments = ["-m", "better_me_edge.cli", "ui", "--port", "\(uiPort)", "--no-browser"]
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = pythonPath
        env["PYTHONUNBUFFERED"] = "1"
        env["BETTER_ME_MANAGED_BY_APP"] = "1"
        let extraPaths = "\(NSHomeDirectory())/.local/bin:/opt/homebrew/bin:/usr/local/bin"
        env["PATH"] = "\(extraPaths):\(env["PATH"] ?? "/usr/bin:/bin")"
        proc.environment = env

        let launchedAt = Date()
        lastLaunchTime = launchedAt
        isIntentionalStop = false

        proc.terminationHandler = { [weak self] finishedProc in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if self.isIntentionalStop { return }
                let code = finishedProc.terminationStatus
                if code == 42 {
                    NSLog("Better Me Edge requested hot-update restart (exit 42); relaunching...")
                    self.startEdgeProcess()
                    return
                }
                let elapsed = Date().timeIntervalSince(launchedAt)
                if code != 0, elapsed < 5.0, let badRuntime = self.activeRuntimePath {
                    NSLog("Hot-updated runtime failed on startup (exit \(code)); rolling back to bundled runtime.")
                    self.failedRuntimePaths.insert(badRuntime)
                    self.clearBrokenRuntimePointer()
                    self.startEdgeProcess()
                }
            }
        }

        do {
            try proc.run()
            self.process = proc
        } catch {
            NSLog("Better Me Edge failed to start: \(error)")
        }
    }

    private func stopEdgeProcess() {
        isIntentionalStop = true
        if let proc = self.process, proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(2.5)
            while proc.isRunning && Date() < deadline { usleep(50_000) }
            if proc.isRunning { kill(proc.processIdentifier, SIGKILL) }
        }
        self.process = nil
    }

    @objc private func openDashboard() {
        if let url = URL(string: "http://127.0.0.1:\(uiPort)") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openFullDiskAccess() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func restartEdge() {
        startEdgeProcess()
    }

    @objc private func quitApp() {
        stopEdgeProcess()
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = EdgeAppDelegate()
app.delegate = delegate
app.run()
"""


def _run(cmd: list[str]) -> None:
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {(res.stderr or res.stdout).strip()}")


def build_edge_app(*, project_root: Path, output_dir: Path, sign_identity: str = "-") -> Path:
    root = project_root.expanduser().resolve()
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

    # Compile lightweight native Swift menu bar host
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        swift_file = Path(tmp) / "BetterMeEdge.swift"
        swift_file.write_text(_EDGE_MENUBAR_SWIFT, encoding="utf-8")
        _run(
            [
                "swiftc",
                "-swift-version",
                "5",
                "-O",
                "-framework",
                "Cocoa",
                str(swift_file),
                "-o",
                str(macos_dir / EXECUTABLE_NAME),
            ]
        )

    info_plist = {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleDisplayName": "Better Me Edge",
        "CFBundleExecutable": EXECUTABLE_NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "Better Me Edge",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "0.4.6",
        "CFBundleVersion": "10",
        "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    }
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
    parser = argparse.ArgumentParser(description="Build self-contained Better Me Edge.app (and optional .dmg).")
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
    print(f"Built self-contained app: {app}")
    if args.dmg:
        dmg = build_dmg(app, out_dir / "BetterMe-Edge-macos.dmg")
        print(f"Built DMG: {dmg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
