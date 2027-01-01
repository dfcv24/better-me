import Cocoa
import Foundation
import QuartzCore

// MARK: - Helpers

private func loadDotEnv(at url: URL) -> [String: String] {
    guard let raw = try? String(contentsOf: url, encoding: .utf8) else { return [:] }
    var values: [String: String] = [:]
    for rawLine in raw.components(separatedBy: .newlines) {
        let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
        if line.isEmpty || line.hasPrefix("#") { continue }
        guard let eqIdx = line.firstIndex(of: "=") else { continue }
        let key = String(line[..<eqIdx]).trimmingCharacters(in: .whitespaces)
        var val = String(line[line.index(after: eqIdx)...]).trimmingCharacters(in: .whitespaces)
        if val.count >= 2 && ((val.hasPrefix("\"") && val.hasSuffix("\"")) || (val.hasPrefix("'") && val.hasSuffix("'"))) {
            val = String(val.dropFirst().dropLast())
        }
        values[key] = val
    }
    return values
}

private func formatDotEnvValue(_ value: String) -> String {
    let sanitized = value
        .replacingOccurrences(of: "\r", with: "")
        .replacingOccurrences(of: "\n", with: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    if sanitized.contains(" ") || sanitized.contains("#") || sanitized.contains("\"") || sanitized.contains("'") {
        if !sanitized.contains("\"") {
            return "\"\(sanitized)\""
        }
        if !sanitized.contains("'") {
            return "'\(sanitized)'"
        }
        // Preserve values containing both single and double quotes verbatim (no silent char deletion)
        return sanitized
    }
    return sanitized
}

/// Safely updates specified keys in `.env` while preserving comments, blank lines, and all untouched keys.
/// Deduplicates updated keys, refuses to wipe existing `.env` on read errors, fsyncs, and atomically writes with 0600 permissions.
private func saveDotEnvUpdates(at envURL: URL, exampleURL: URL, updates: [String: String]) throws {
    let fm = FileManager.default
    let baseText: String
    if fm.fileExists(atPath: envURL.path) {
        // Never silently fall back to .env.example if an existing .env cannot be read
        baseText = try String(contentsOf: envURL, encoding: .utf8)
    } else if fm.fileExists(atPath: exampleURL.path), let tmpl = try? String(contentsOf: exampleURL, encoding: .utf8) {
        baseText = tmpl
    } else {
        baseText = "# Better Me local configuration\n"
    }

    var remaining = updates
    var appliedKeys = Set<String>()
    var outLines: [String] = []
    for rawLine in baseText.components(separatedBy: "\n") {
        let trimmed = rawLine.trimmingCharacters(in: .whitespaces)
        if !trimmed.isEmpty, !trimmed.hasPrefix("#"), let eqIdx = trimmed.firstIndex(of: "=") {
            let key = String(trimmed[..<eqIdx]).trimmingCharacters(in: .whitespaces)
            if appliedKeys.contains(key) {
                continue
            }
            if let newVal = remaining.removeValue(forKey: key) {
                outLines.append("\(key)=\(formatDotEnvValue(newVal))")
                appliedKeys.insert(key)
                continue
            }
        }
        outLines.append(rawLine)
    }

    if !remaining.isEmpty {
        if let last = outLines.last, !last.trimmingCharacters(in: .whitespaces).isEmpty {
            outLines.append("")
        }
        for key in remaining.keys.sorted() {
            if let val = remaining[key] {
                outLines.append("\(key)=\(formatDotEnvValue(val))")
            }
        }
    }

    let finalText = outLines.joined(separator: "\n") + (outLines.last == "" ? "" : "\n")
    let dirURL = envURL.deletingLastPathComponent()
    let tmpURL = dirURL.appendingPathComponent(".\(envURL.lastPathComponent).\(ProcessInfo.processInfo.processIdentifier).\(UUID().uuidString.prefix(8)).tmp")
    let fd = open(tmpURL.path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
    guard fd >= 0 else {
        throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
    }
    var fdClosed = false
    let fh = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
    do {
        try fh.write(contentsOf: Data(finalText.utf8))
        try fh.synchronize()
        try fh.close()
        fdClosed = true
        if rename(tmpURL.path, envURL.path) != 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
    } catch {
        if !fdClosed {
            _ = Darwin.close(fd)
        }
        unlink(tmpURL.path)
        throw error
    }
}

private func isTruthy(_ value: String?) -> Bool {
    guard let raw = value?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() else { return false }
    return raw == "1" || raw == "true" || raw == "yes" || raw == "on"
}

private struct DigestProgressSnapshot {
    let totalInbox: Int
    let realtimeCount: Int
    let bootstrapCount: Int
    let bootstrapInitial: Int
    let bootstrapDigested: Int
    let bootstrapDays: Int
    let paused: Bool
    let pausedReason: String

    var menuTitle: String? {
        if paused && (totalInbox > 0 || !pausedReason.isEmpty) {
            let reason = pausedReason.isEmpty ? "遇到异常" : pausedReason
            return totalInbox > 0
                ? "⚠ 后台消化暂停：\(reason)（剩 \(totalInbox) 批）"
                : "⚠ 后台消化暂停：\(reason)"
        }
        guard totalInbox > 0 else { return nil }
        if bootstrapCount > 0 {
            let rtTag = realtimeCount > 0 ? " · 实时插队 \(realtimeCount)" : ""
            if bootstrapInitial > 0 {
                return "↻ 后台消化中：历史 \(bootstrapDigested)/\(bootstrapInitial)（剩 \(bootstrapCount) 批）\(rtTag)"
            }
            return "↻ 后台消化中：历史剩 \(bootstrapCount) 批\(rtTag)"
        }
        return "↻ 后台消化中：实时新消息 \(realtimeCount) 条"
    }

    var footerSummary: String? {
        if paused && (totalInbox > 0 || !pausedReason.isEmpty) {
            let reason = pausedReason.isEmpty ? "遇到异常" : pausedReason
            return "⚠ 后台消化已暂停（\(reason)），剩余 \(totalInbox) 批，恢复后自动从断点续跑"
        }
        guard totalInbox > 0 else { return nil }
        if bootstrapCount > 0 {
            let rtTag = realtimeCount > 0 ? "，实时新消息 \(realtimeCount) 条正优先插队" : "，实时新消息会自动插队"
            if bootstrapInitial > 0 {
                return "↻ 后台消化中：历史 \(bootstrapDigested)/\(bootstrapInitial)（剩 \(bootstrapCount) 批\(rtTag)）"
            }
            return "↻ 后台消化中：剩余历史 \(bootstrapCount) 批（\(rtTag.trimmingCharacters(in: CharacterSet(charactersIn: "，")))）"
        }
        return "↻ 后台正在消化 \(realtimeCount) 条实时新消息…"
    }
}

private func loadDigestProgressSnapshot(workspaceDir: URL, stateDir: URL) -> DigestProgressSnapshot {
    let fm = FileManager.default
    let inboxURL = workspaceDir.appendingPathComponent("inbox", isDirectory: true)
    var totalInbox = 0
    var bootstrapCount = 0
    var realtimeCount = 0

    if let enumerator = fm.enumerator(
        at: inboxURL,
        includingPropertiesForKeys: [.isRegularFileKey],
        options: [.skipsHiddenFiles]
    ) {
        for case let fileURL as URL in enumerator {
            guard (try? fileURL.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else { continue }
            totalInbox += 1
            var isBootstrap = false
            if let fh = try? FileHandle(forReadingFrom: fileURL) {
                let data = fh.readData(ofLength: 4096)
                try? fh.close()
                let head = String(decoding: data, as: UTF8.self)
                if head.hasPrefix("---\n"),
                   let endRange = head.range(of: "\n---\n", range: head.index(head.startIndex, offsetBy: 4)..<head.endIndex) {
                    let fmBlock = head[head.index(head.startIndex, offsetBy: 4)..<endRange.lowerBound]
                    for line in fmBlock.components(separatedBy: .newlines) where line.hasPrefix("tags:") {
                        let tags = line.dropFirst(5).components(separatedBy: ",").map {
                            $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                        }
                        if tags.contains("bootstrap") {
                            isBootstrap = true
                            break
                        }
                    }
                }
            }
            if isBootstrap {
                bootstrapCount += 1
            } else {
                realtimeCount += 1
            }
        }
    }

    let statusObj = readJSONDict(at: stateDir.appendingPathComponent("digest_status.json")) ?? [:]
    let bsObj = (statusObj["bootstrap"] as? [String: Any]) ?? [:]
    let bsActive = (bsObj["active"] as? Bool) ?? false
    let storedInit = (bsObj["initial_total"] as? Int) ?? 0
    let bootstrapInitial = (bsActive || bootstrapCount > 0) ? max(storedInit, bootstrapCount) : 0
    let bootstrapDigested = bootstrapInitial > 0 ? max(0, bootstrapInitial - bootstrapCount) : 0
    let bootstrapDays = (bsObj["days"] as? Int) ?? 0
    let paused = (statusObj["paused"] as? Bool) ?? false
    let pausedReason = ((statusObj["paused_reason"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)

    return DigestProgressSnapshot(
        totalInbox: totalInbox,
        realtimeCount: realtimeCount,
        bootstrapCount: bootstrapCount,
        bootstrapInitial: bootstrapInitial,
        bootstrapDigested: bootstrapDigested,
        bootstrapDays: bootstrapDays,
        paused: paused,
        pausedReason: pausedReason
    )
}

private func readJSONDict(at url: URL) -> [String: Any]? {
    guard let data = try? Data(contentsOf: url),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return nil
    }
    return obj
}

private func parseJSONFromOutput(_ text: String) -> [String: Any]? {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard let start = trimmed.firstIndex(of: "{") else { return nil }
    let sub = String(trimmed[start...])
    guard let data = sub.data(using: .utf8),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        return nil
    }
    return obj
}

private func shortTimeString(_ iso: String?) -> String {
    guard let raw = iso?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty else { return "" }
    let normalized = raw.replacingOccurrences(of: "T", with: " ")
    if normalized.count >= 16 {
        return String(normalized.prefix(16).suffix(5))
    }
    return ""
}

/// Zero-prompt macOS Full Disk Access preflight probe.
private func hasFullDiskAccess() -> Bool {
    return access("/Library/Application Support/com.apple.TCC/TCC.db", R_OK) == 0
}

private func openFeishuApp() -> Bool {
    let candidates = [
        "/Applications/Feishu.app",
        "/Applications/Lark.app",
        NSHomeDirectory() + "/Applications/Feishu.app",
        NSHomeDirectory() + "/Applications/Lark.app",
    ]
    let fm = FileManager.default
    for path in candidates where fm.fileExists(atPath: path) {
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = true
        NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: path), configuration: cfg, completionHandler: nil)
        return true
    }
    if let webURL = URL(string: "https://www.feishu.cn/messenger/") {
        NSWorkspace.shared.open(webURL)
        return true
    }
    return false
}

private func localIPv4Addresses() -> Set<String> {
    var result: Set<String> = ["127.0.0.1", "localhost", "::1", "0.0.0.0"]
    var ifaddr: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&ifaddr) == 0, let firstAddr = ifaddr else { return result }
    defer { freeifaddrs(ifaddr) }
    var ptr: UnsafeMutablePointer<ifaddrs>? = firstAddr
    while let cur = ptr {
        let flags = Int32(cur.pointee.ifa_flags)
        let isUp = (flags & IFF_UP) != 0
        if isUp, let addr = cur.pointee.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) {
            var hostname = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            if getnameinfo(addr, socklen_t(addr.pointee.sa_len), &hostname, socklen_t(hostname.count), nil, 0, NI_NUMERICHOST) == 0 {
                let ip = String(cString: hostname)
                if !ip.isEmpty { result.insert(ip) }
            }
        }
        ptr = cur.pointee.ifa_next
    }
    return result
}

private func resolveExecutable(_ candidates: [String]) -> String? {
    let fm = FileManager.default
    for path in candidates {
        let expanded = (path as NSString).expandingTildeInPath
        if fm.isExecutableFile(atPath: expanded) {
            return expanded
        }
    }
    return nil
}

private func openAppendLogFile(at url: URL) -> FileHandle? {
    let fm = FileManager.default
    try? fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    if !fm.fileExists(atPath: url.path) {
        fm.createFile(atPath: url.path, contents: nil)
    }
    guard let fh = try? FileHandle(forWritingTo: url) else { return nil }
    fh.seekToEndOfFile()
    return fh
}

private func appendAppLog(at url: URL, message: String) {
    guard let fh = openAppendLogFile(at: url) else { return }
    let ts = ISO8601DateFormatter().string(from: Date())
    let line = "[\(ts)] \(message)\n"
    fh.write(Data(line.utf8))
    try? fh.close()
}

// MARK: - Native Clickable Glass Toast (In-Process, Multi-Monitor, Zero Subprocess)

private final class ToastClickView: NSView {
    var onClick: (() -> Void)?
    var onHoverChanged: ((Bool) -> Void)?
    private var tracking: NSTrackingArea?

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let t = tracking { removeTrackingArea(t) }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        tracking = area
    }

    override func mouseEntered(with event: NSEvent) { onHoverChanged?(true) }
    override func mouseExited(with event: NSEvent) { onHoverChanged?(false) }
    override func mouseUp(with event: NSEvent) { onClick?() }
}

private final class ToastBadgeView: NSView {
    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        let circleRect = bounds.insetBy(dx: 1, dy: 1)
        let path = NSBezierPath(ovalIn: circleRect)
        let grad = NSGradient(
            starting: NSColor(calibratedRed: 0.14, green: 0.22, blue: 0.44, alpha: 1.0),
            ending: NSColor(calibratedRed: 0.27, green: 0.48, blue: 0.92, alpha: 1.0)
        )
        grad?.draw(in: path, angle: -45)
        NSColor(calibratedWhite: 1.0, alpha: 0.28).setStroke()
        path.lineWidth = 1.0
        path.stroke()

        let cfg = NSImage.SymbolConfiguration(pointSize: 18, weight: .semibold)
        if let sym = NSImage(systemSymbolName: "brain.head.profile", accessibilityDescription: nil)?
            .withSymbolConfiguration(cfg)
        {
            let tinted = NSImage(size: sym.size)
            tinted.lockFocus()
            sym.draw(in: NSRect(origin: .zero, size: sym.size))
            NSColor.white.set()
            NSRect(origin: .zero, size: sym.size).fill(using: .sourceAtop)
            tinted.unlockFocus()
            let origin = NSPoint(
                x: (bounds.width - sym.size.width) / 2.0,
                y: (bounds.height - sym.size.height) / 2.0
            )
            tinted.draw(in: NSRect(origin: origin, size: sym.size))
        }
    }
}

final class BetterMeToastPresenter: NSObject {
    private var panel: NSPanel?
    private var dismissTimer: Timer?
    private var isHovered = false
    private let workspaceDir: URL

    init(workspaceDir: URL) {
        self.workspaceDir = workspaceDir
    }

    func show(title: String, body: String, actionPath: String = "", actionURL: String = "") {
        DispatchQueue.main.async { [weak self] in
            self?.presentOnMain(title: title, body: body, actionPath: actionPath, actionURL: actionURL)
        }
    }

    private func presentOnMain(title: String, body: String, actionPath: String, actionURL: String) {
        dismissTimer?.invalidate()
        panel?.orderOut(nil)
        panel = nil
        isHovered = false

        let mouse = NSEvent.mouseLocation
        let targetScreen = NSScreen.screens.first(where: { $0.frame.contains(mouse) })
            ?? NSScreen.main
            ?? NSScreen.screens.first
        guard let screen = targetScreen else { return }
        let vis = screen.visibleFrame

        let w: CGFloat = 356
        let h: CGFloat = 82
        let targetFrame = NSRect(x: vis.maxX - w - 16, y: vis.maxY - h - 14, width: w, height: h)
        let startFrame = NSRect(x: vis.maxX + 16, y: targetFrame.origin.y, width: w, height: h)

        let p = NSPanel(
            contentRect: startFrame,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.level = .statusBar
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]
        p.ignoresMouseEvents = false

        let clickRoot = ToastClickView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        clickRoot.wantsLayer = true
        clickRoot.layer?.cornerRadius = 16
        clickRoot.layer?.masksToBounds = true
        clickRoot.layer?.borderWidth = 0.75
        clickRoot.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.14).cgColor

        let glass = NSVisualEffectView(frame: clickRoot.bounds)
        glass.material = .hudWindow
        glass.blendingMode = .behindWindow
        glass.state = .active
        glass.autoresizingMask = [.width, .height]
        clickRoot.addSubview(glass)

        let badgeSize: CGFloat = 40
        let badge = ToastBadgeView(frame: NSRect(x: 14, y: (h - badgeSize) / 2.0, width: badgeSize, height: badgeSize))
        clickRoot.addSubview(badge)

        let textX: CGFloat = 64
        let titleLbl = NSTextField(labelWithString: title)
        titleLbl.frame = NSRect(x: textX, y: h - 30, width: w - textX - 32, height: 18)
        titleLbl.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        titleLbl.textColor = .labelColor
        titleLbl.lineBreakMode = .byTruncatingTail
        titleLbl.maximumNumberOfLines = 1
        clickRoot.addSubview(titleLbl)

        let bodyLbl = NSTextField(wrappingLabelWithString: body)
        bodyLbl.frame = NSRect(x: textX, y: 10, width: w - textX - 18, height: 38)
        bodyLbl.font = NSFont.systemFont(ofSize: 12, weight: .regular)
        bodyLbl.textColor = .secondaryLabelColor
        bodyLbl.usesSingleLineMode = false
        bodyLbl.maximumNumberOfLines = 2
        bodyLbl.lineBreakMode = .byWordWrapping
        bodyLbl.cell?.wraps = true
        bodyLbl.cell?.truncatesLastVisibleLine = true
        clickRoot.addSubview(bodyLbl)

        let closeBtn = NSButton(frame: NSRect(x: w - 28, y: h - 28, width: 18, height: 18))
        closeBtn.title = "✕"
        closeBtn.isBordered = false
        closeBtn.font = NSFont.systemFont(ofSize: 10, weight: .semibold)
        closeBtn.contentTintColor = NSColor.secondaryLabelColor.withAlphaComponent(0.8)
        closeBtn.target = self
        closeBtn.action = #selector(dismissNow)
        clickRoot.addSubview(closeBtn)

        clickRoot.onHoverChanged = { [weak self] hovered in
            self?.isHovered = hovered
            if hovered {
                self?.dismissTimer?.invalidate()
            } else {
                self?.scheduleDismiss(after: 3.0)
            }
        }
        clickRoot.onClick = { [weak self] in
            self?.handleToastClick(actionPath: actionPath, actionURL: actionURL)
        }

        p.contentView = clickRoot
        p.alphaValue = 0.0
        p.orderFrontRegardless()
        self.panel = p

        NSSound(named: NSSound.Name("Glass"))?.play()

        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.24
            ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
            p.animator().setFrame(targetFrame, display: true)
            p.animator().alphaValue = 1.0
        }
        scheduleDismiss(after: 7.0)
    }

    private func handleToastClick(actionPath: String, actionURL: String) {
        dismissNow()
        let fm = FileManager.default
        if !actionPath.isEmpty {
            let resolvedURL: URL
            if actionPath.hasPrefix("/") || actionPath.hasPrefix("~") {
                resolvedURL = URL(fileURLWithPath: (actionPath as NSString).expandingTildeInPath)
            } else {
                resolvedURL = workspaceDir.appendingPathComponent(actionPath)
            }
            if fm.fileExists(atPath: resolvedURL.path) {
                NSWorkspace.shared.activateFileViewerSelecting([resolvedURL])
                return
            }
        }
        if !actionURL.isEmpty,
           let url = URL(string: actionURL),
           let scheme = url.scheme?.lowercased(),
           (scheme == "http" || scheme == "https") {
            NSWorkspace.shared.open(url)
            return
        }
        _ = openFeishuApp()
    }

    private func scheduleDismiss(after seconds: TimeInterval) {
        dismissTimer?.invalidate()
        dismissTimer = Timer.scheduledTimer(withTimeInterval: seconds, repeats: false) { [weak self] _ in
            guard let self, !self.isHovered else { return }
            self.dismissNow()
        }
    }

    @objc func dismissNow() {
        dismissTimer?.invalidate()
        guard let p = panel else { return }
        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.18
            p.animator().alphaValue = 0.0
        }, completionHandler: { [weak self] in
            p.orderOut(nil)
            if self?.panel === p {
                self?.panel = nil
            }
        })
    }
}

// MARK: - File-Based Toast Queue Watcher (Zero HTTP Port)

final class ToastQueueWatcher {
    private let queueDir: URL
    private let readyMarkerURL: URL
    private let onToast: (String, String, String, String) -> Void
    private var dirFD: Int32 = -1
    private var source: DispatchSourceFileSystemObject?
    private let workQueue = DispatchQueue(label: "com.better-me.toast-queue")

    init(stateDir: URL, onToast: @escaping (String, String, String, String) -> Void) {
        self.queueDir = stateDir.appendingPathComponent("toast_queue", isDirectory: true)
        self.readyMarkerURL = stateDir.appendingPathComponent("app_toast_ready.json")
        self.onToast = onToast
    }

    func start() {
        let fm = FileManager.default
        try? fm.createDirectory(at: queueDir, withIntermediateDirectories: true)

        let payload: [String: Any] = [
            "pid": ProcessInfo.processInfo.processIdentifier,
            "started_at": ISO8601DateFormatter().string(from: Date()),
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted]) {
            try? data.write(to: readyMarkerURL, options: .atomic)
        }

        drainQueue()

        dirFD = open(queueDir.path, O_EVTONLY)
        if dirFD >= 0 {
            let src = DispatchSource.makeFileSystemObjectSource(
                fileDescriptor: dirFD,
                eventMask: [.write, .extend, .attrib],
                queue: workQueue
            )
            src.setEventHandler { [weak self] in self?.drainQueue() }
            src.setCancelHandler { [weak self] in
                if let fd = self?.dirFD, fd >= 0 {
                    close(fd)
                    self?.dirFD = -1
                }
            }
            src.resume()
            source = src
        }
    }

    func drainQueue() {
        workQueue.async { [weak self] in
            guard let self else { return }
            let fm = FileManager.default
            guard let files = try? fm.contentsOfDirectory(at: self.queueDir, includingPropertiesForKeys: nil) else {
                return
            }
            let jsonFiles = files
                .filter { $0.pathExtension == "json" && !$0.lastPathComponent.hasPrefix(".") }
                .sorted { $0.lastPathComponent < $1.lastPathComponent }
            for file in jsonFiles {
                guard let obj = readJSONDict(at: file) else {
                    try? fm.removeItem(at: file)
                    continue
                }
                try? fm.removeItem(at: file)
                let title = (obj["title"] as? String) ?? "Better Me"
                let body = (obj["body"] as? String) ?? ""
                let actionPath = (obj["action_path"] as? String) ?? ""
                let actionURL = (obj["action_url"] as? String) ?? ""
                self.onToast(title, body, actionPath, actionURL)
            }
        }
    }

    func stop() {
        source?.cancel()
        source = nil
        try? FileManager.default.removeItem(at: readyMarkerURL)
    }
}

// MARK: - Revealable Secret Field (Masked Bullets + Show/Hide Toggle)

private final class RevealableSecretField: NSView, NSTextFieldDelegate {
    private let secureField = NSSecureTextField()
    private let plainField = NSTextField()
    private let toggleBtn = NSButton(title: "显示", target: nil, action: nil)
    private var isRevealed = false
    var onEndEditing: (() -> Void)?

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        setup()
    }

    required init?(coder: NSCoder) { fatalError() }

    private func setup() {
        toggleBtn.bezelStyle = .rounded
        toggleBtn.controlSize = .small
        toggleBtn.font = NSFont.systemFont(ofSize: 11)
        toggleBtn.target = self
        toggleBtn.action = #selector(onToggle)

        secureField.delegate = self
        plainField.delegate = self
        plainField.isHidden = true
        addSubview(secureField)
        addSubview(plainField)
        addSubview(toggleBtn)
        layoutSubviews()
    }

    func controlTextDidEndEditing(_ obj: Notification) {
        onEndEditing?()
    }

    override var frame: NSRect {
        didSet { layoutSubviews() }
    }

    private func layoutSubviews() {
        let btnW: CGFloat = 46
        let gap: CGFloat = 6
        let fieldW = max(60, bounds.width - btnW - gap)
        let fieldRect = NSRect(x: 0, y: 0, width: fieldW, height: bounds.height)
        secureField.frame = fieldRect
        plainField.frame = fieldRect
        toggleBtn.frame = NSRect(x: fieldW + gap, y: 1, width: btnW, height: max(20, bounds.height - 2))
    }

    var placeholderString: String? {
        get { secureField.placeholderString }
        set {
            secureField.placeholderString = newValue
            plainField.placeholderString = newValue
        }
    }

    var stringValue: String {
        get { isRevealed ? plainField.stringValue : secureField.stringValue }
        set {
            secureField.stringValue = newValue
            plainField.stringValue = newValue
        }
    }

    @objc private func onToggle() {
        if isRevealed {
            secureField.stringValue = plainField.stringValue
            plainField.isHidden = true
            secureField.isHidden = false
            toggleBtn.title = "显示"
            isRevealed = false
        } else {
            plainField.stringValue = secureField.stringValue
            secureField.isHidden = true
            plainField.isHidden = false
            toggleBtn.title = "隐藏"
            isRevealed = true
        }
    }
}

// MARK: - 2-Tab Native Settings & Onboarding Window (Auto-Save + Live Progress)

final class SettingsWindowController: NSWindowController, NSTextFieldDelegate, NSWindowDelegate {
    private let projectRoot: URL
    private let workspaceDir: URL
    private let stateDir: URL
    private let logsDir: URL

    var onSaveAndRestart: (() -> Void)?
    var onFeishuAuth: ((@escaping (Bool, String) -> Void) -> Void)?
    var onBootstrapAll: ((Int, @escaping (Bool, String) -> Void) -> Void)?
    var onTestLLM: ((String, String, String, String, Bool, Bool, String, @escaping (Bool, String) -> Void) -> Void)?
    var onTestWechat: ((@escaping (Bool, String) -> Void) -> Void)?
    var onSetupWechat: ((@escaping (Bool, String) -> Void) -> Void)?
    var onToastFeedback: ((String, String) -> Void)?
    var onOpenActivityLog: (() -> Void)?

    private var isLoadingFromDisk = false
    private var pendingRestartWorkItem: DispatchWorkItem?
    private var isBootstrapping = false
    private var isAuthorizingFeishu = false
    private var isSettingUpWechat = false

    // Tab 1: Model & Brain
    private struct ModelPreset {
        let title: String
        let provider: String
        let baseURL: String
        let model: String
        let isLocal: Bool
    }
    private let presets: [ModelPreset] = [
        ModelPreset(title: "DeepSeek", provider: "openai_compat", baseURL: "https://api.deepseek.com/v1", model: "deepseek-chat", isLocal: false),
        ModelPreset(title: "OpenAI", provider: "openai_compat", baseURL: "https://api.openai.com/v1", model: "gpt-4.1", isLocal: false),
        ModelPreset(title: "Anthropic (Claude)", provider: "anthropic", baseURL: "https://api.anthropic.com", model: "claude-sonnet-4-5", isLocal: false),
        ModelPreset(title: "Google Gemini", provider: "gemini", baseURL: "https://generativelanguage.googleapis.com", model: "gemini-2.5-pro", isLocal: false),
        ModelPreset(title: "本地 Ollama（离线）", provider: "openai_compat", baseURL: "http://localhost:11434/v1", model: "qwen2.5:14b", isLocal: true),
        ModelPreset(title: "自定义 OpenAI 兼容接口", provider: "openai_compat", baseURL: "", model: "", isLocal: false),
    ]
    private let presetPopup = NSPopUpButton()
    private let baseURLField = NSTextField()
    private let modelField = NSTextField()
    private let apiKeyField = RevealableSecretField()
    private let thinkingCheck = NSButton(checkboxWithTitle: "开启深度思考模式", target: nil, action: nil)
    private let reasoningEffortPopup = NSPopUpButton()
    private let reasoningEffortValues = ["low", "medium", "high"]
    private let webFetchCheck = NSButton(checkboxWithTitle: "允许后台联网调研与检索", target: nil, action: nil)
    private let localModelCheck = NSButton(checkboxWithTitle: "本地离线模型（允许处理仅本地隐私数据）", target: nil, action: nil)
    private let testLLMButton = NSButton(title: "测试模型连通性", target: nil, action: nil)
    private let testLLMResultLabel = NSTextField(labelWithString: "")

    // Tab 2: Sources (Feishu + WeChat)
    private let feishuModeControl = NSSegmentedControl(labels: ["团队共享网关（推荐）", "独立自建飞书应用"], trackingMode: .selectOne, target: nil, action: nil)
    private let relayGroupView = NSView()
    private let relayURLField = NSTextField()
    private let relaySecretField = RevealableSecretField()
    private let directGroupView = NSView()
    private let appIdField = NSTextField()
    private let appSecretField = RevealableSecretField()
    private let feishuStatusLabel = NSTextField(labelWithString: "")
    private let feishuAuthBtn = NSButton(title: "去飞书授权…", target: nil, action: nil)

    private let wechatEnableCheck = NSButton(checkboxWithTitle: "启用本地微信只读采集（macOS 微信 4.x）", target: nil, action: nil)
    private let wechatStatusLabel = NSTextField(labelWithString: "")
    private let wechatSetupBtn = NSButton(title: "一键配置微信", target: nil, action: nil)
    private let wechatSpinner = NSProgressIndicator()
    private let wechatTestBtn = NSButton(title: "检测连接", target: nil, action: nil)
    private let bootstrapDaysField = NSTextField(string: "30")
    private let bootAllBtn = NSButton(title: "开始历史冷启动", target: nil, action: nil)
    private let bootSpinner = NSProgressIndicator()

    // Shared Footer
    private let footerSpinner = NSProgressIndicator()
    private let footerStatusLabel = NSTextField(labelWithString: "更改将自动保存并生效")
    private let tabView = NSTabView()

    init(projectRoot: URL, workspaceDir: URL, stateDir: URL, logsDir: URL) {
        self.projectRoot = projectRoot
        self.workspaceDir = workspaceDir
        self.stateDir = stateDir
        self.logsDir = logsDir

        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 620, height: 556),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        win.title = "Better Me · 偏好设置与配置向导"
        win.isReleasedWhenClosed = false
        win.center()
        super.init(window: win)
        win.delegate = self
        buildUI(in: win)
        reloadFromDisk()
    }

    required init?(coder: NSCoder) { fatalError() }

    private func makeLabel(_ text: String, size: CGFloat = 12, weight: NSFont.Weight = .regular, color: NSColor = .labelColor) -> NSTextField {
        let lbl = NSTextField(labelWithString: text)
        lbl.font = NSFont.systemFont(ofSize: size, weight: weight)
        lbl.textColor = color
        return lbl
    }

    private func makeCard(frame: NSRect) -> NSBox {
        let box = NSBox(frame: frame)
        box.boxType = .custom
        box.cornerRadius = 10
        box.borderWidth = 1.0
        box.borderColor = NSColor.separatorColor.withAlphaComponent(0.5)
        box.fillColor = NSColor.controlBackgroundColor
        box.contentViewMargins = NSSize(width: 12, height: 8)
        return box
    }

    private func buildUI(in win: NSWindow) {
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 620, height: 556))
        win.contentView = root

        // Top Header
        let badge = ToastBadgeView(frame: NSRect(x: 22, y: 502, width: 36, height: 36))
        root.addSubview(badge)
        let titleLbl = makeLabel("Better Me", size: 16, weight: .semibold)
        titleLbl.frame = NSRect(x: 68, y: 519, width: 200, height: 20)
        root.addSubview(titleLbl)
        let subLbl = makeLabel("所有首次配置与偏好修改都在此完成，日常直接在飞书私聊对话。", size: 12, color: .secondaryLabelColor)
        subLbl.frame = NSRect(x: 68, y: 501, width: 520, height: 16)
        root.addSubview(subLbl)

        // TabView
        tabView.frame = NSRect(x: 18, y: 60, width: 584, height: 432)
        root.addSubview(tabView)

        let tab1 = NSTabViewItem(identifier: "model")
        tab1.label = "模型与偏好"
        tab1.view = buildModelTab()
        tabView.addTabViewItem(tab1)

        let tab2 = NSTabViewItem(identifier: "sources")
        tab2.label = "信息源接入"
        tab2.view = buildSourcesTab()
        tabView.addTabViewItem(tab2)

        // Bottom Divider + Unified Footer Bar
        let sep = NSBox(frame: NSRect(x: 0, y: 54, width: 620, height: 1))
        sep.boxType = .separator
        root.addSubview(sep)

        let logsBtn = NSButton(title: "后台日志…", target: self, action: #selector(onOpenLogsClicked))
        logsBtn.bezelStyle = .rounded
        logsBtn.controlSize = .small
        logsBtn.frame = NSRect(x: 18, y: 15, width: 82, height: 24)
        root.addSubview(logsBtn)

        footerSpinner.style = .spinning
        footerSpinner.controlSize = .small
        footerSpinner.isDisplayedWhenStopped = false
        footerSpinner.frame = NSRect(x: 108, y: 19, width: 16, height: 16)
        root.addSubview(footerSpinner)

        footerStatusLabel.font = NSFont.systemFont(ofSize: 12)
        footerStatusLabel.textColor = .secondaryLabelColor
        footerStatusLabel.lineBreakMode = .byTruncatingTail
        footerStatusLabel.frame = NSRect(x: 128, y: 18, width: 344, height: 18)
        root.addSubview(footerStatusLabel)

        let goFeishuBtn = NSButton(title: "打开飞书对话", target: self, action: #selector(onOpenFeishuClicked))
        goFeishuBtn.bezelStyle = .rounded
        goFeishuBtn.frame = NSRect(x: 480, y: 12, width: 120, height: 32)
        root.addSubview(goFeishuBtn)
    }

    // MARK: Tab 1 — Model & Preferences

    private func buildModelTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 564, height: 386))

        let card = makeCard(frame: NSRect(x: 8, y: 178, width: 548, height: 198))
        v.addSubview(card)

        let lblX: CGFloat = 16
        let fldX: CGFloat = 110
        let fldW: CGFloat = 420

        presetPopup.removeAllItems()
        for p in presets { presetPopup.addItem(withTitle: p.title) }
        presetPopup.target = self
        presetPopup.action = #selector(onPresetChanged)

        baseURLField.placeholderString = "例如 https://api.deepseek.com/v1"
        baseURLField.delegate = self
        modelField.placeholderString = "例如 deepseek-chat / gpt-4.1 / claude-sonnet-4-5"
        modelField.delegate = self
        apiKeyField.placeholderString = "输入对应模型厂商 API Key"
        apiKeyField.onEndEditing = { [weak self] in self?.onControlChanged() }

        let rows: [(String, NSView, CGFloat)] = [
            ("模型预设", presetPopup, 158),
            ("接口地址", baseURLField, 126),
            ("模型名称", modelField, 94),
            ("API Key", apiKeyField, 62),
        ]
        for (title, ctrl, y) in rows {
            let l = makeLabel(title, size: 12, weight: .medium, color: .secondaryLabelColor)
            l.frame = NSRect(x: lblX, y: y + 3, width: 86, height: 18)
            card.addSubview(l)
            ctrl.frame = NSRect(x: fldX, y: y, width: fldW, height: 24)
            card.addSubview(ctrl)
        }

        testLLMButton.bezelStyle = .rounded
        testLLMButton.target = self
        testLLMButton.action = #selector(onTestLLMClicked)
        testLLMButton.frame = NSRect(x: fldX, y: 14, width: 132, height: 30)
        card.addSubview(testLLMButton)

        testLLMResultLabel.font = NSFont.systemFont(ofSize: 12)
        testLLMResultLabel.textColor = .secondaryLabelColor
        testLLMResultLabel.lineBreakMode = .byTruncatingTail
        testLLMResultLabel.frame = NSRect(x: fldX + 142, y: 19, width: 278, height: 20)
        card.addSubview(testLLMResultLabel)

        // Capabilities card
        let capCard = makeCard(frame: NSRect(x: 8, y: 46, width: 548, height: 120))
        v.addSubview(capCard)

        let capTitle = makeLabel("大脑偏好", size: 13, weight: .semibold)
        capTitle.frame = NSRect(x: 16, y: 90, width: 200, height: 18)
        capCard.addSubview(capTitle)

        thinkingCheck.frame = NSRect(x: 16, y: 64, width: 156, height: 20)
        thinkingCheck.target = self
        thinkingCheck.action = #selector(onThinkingToggleChanged)
        capCard.addSubview(thinkingCheck)

        let effortLbl = makeLabel("思考程度", size: 12, color: .secondaryLabelColor)
        effortLbl.frame = NSRect(x: 184, y: 65, width: 56, height: 18)
        capCard.addSubview(effortLbl)

        reasoningEffortPopup.removeAllItems()
        reasoningEffortPopup.addItems(withTitles: ["低 (low)", "中 (medium)", "高 (high)"])
        reasoningEffortPopup.target = self
        reasoningEffortPopup.action = #selector(onControlChanged)
        reasoningEffortPopup.frame = NSRect(x: 244, y: 62, width: 126, height: 24)
        capCard.addSubview(reasoningEffortPopup)

        webFetchCheck.target = self
        webFetchCheck.action = #selector(onControlChanged)
        webFetchCheck.frame = NSRect(x: 16, y: 40, width: 480, height: 20)
        localModelCheck.target = self
        localModelCheck.action = #selector(onControlChanged)
        localModelCheck.frame = NSRect(x: 16, y: 16, width: 480, height: 20)
        capCard.addSubview(webFetchCheck)
        capCard.addSubview(localModelCheck)

        return v
    }

    // MARK: Tab 2 — Sources (Feishu + WeChat + Unified Bootstrap)

    private func buildSourcesTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 564, height: 386))

        // Feishu Card
        let fsCard = makeCard(frame: NSRect(x: 8, y: 200, width: 548, height: 178))
        v.addSubview(fsCard)

        let fsTitle = makeLabel("飞书（群聊 / 私聊 / 日历 / 文档 / 妙记录音）", size: 13, weight: .semibold)
        fsTitle.frame = NSRect(x: 16, y: 148, width: 320, height: 18)
        fsCard.addSubview(fsTitle)

        feishuModeControl.frame = NSRect(x: 16, y: 114, width: 320, height: 26)
        feishuModeControl.target = self
        feishuModeControl.action = #selector(onFeishuModeChanged)
        fsCard.addSubview(feishuModeControl)

        // Relay group
        relayGroupView.frame = NSRect(x: 16, y: 50, width: 516, height: 58)
        let r1Lbl = makeLabel("网关地址", size: 12, weight: .medium, color: .secondaryLabelColor)
        r1Lbl.frame = NSRect(x: 0, y: 34, width: 80, height: 18)
        relayGroupView.addSubview(r1Lbl)
        relayURLField.placeholderString = "例如 http://192.168.110.29:8780"
        relayURLField.delegate = self
        relayURLField.frame = NSRect(x: 86, y: 31, width: 428, height: 24)
        relayGroupView.addSubview(relayURLField)

        let r2Lbl = makeLabel("访问密钥", size: 12, weight: .medium, color: .secondaryLabelColor)
        r2Lbl.frame = NSRect(x: 0, y: 5, width: 80, height: 18)
        relayGroupView.addSubview(r2Lbl)
        relaySecretField.placeholderString = "可选，若团队网关未设密钥请留空"
        relaySecretField.onEndEditing = { [weak self] in self?.onControlChanged() }
        relaySecretField.frame = NSRect(x: 86, y: 2, width: 428, height: 24)
        relayGroupView.addSubview(relaySecretField)
        fsCard.addSubview(relayGroupView)

        // Direct self-built app group
        directGroupView.frame = NSRect(x: 16, y: 50, width: 516, height: 58)
        let d1Lbl = makeLabel("App ID", size: 12, weight: .medium, color: .secondaryLabelColor)
        d1Lbl.frame = NSRect(x: 0, y: 34, width: 80, height: 18)
        directGroupView.addSubview(d1Lbl)
        appIdField.placeholderString = "飞书开放平台 cli_xxxxxxxx"
        appIdField.delegate = self
        appIdField.frame = NSRect(x: 86, y: 31, width: 428, height: 24)
        directGroupView.addSubview(appIdField)

        let d2Lbl = makeLabel("App Secret", size: 12, weight: .medium, color: .secondaryLabelColor)
        d2Lbl.frame = NSRect(x: 0, y: 5, width: 80, height: 18)
        directGroupView.addSubview(d2Lbl)
        appSecretField.placeholderString = "输入飞书自建应用 App Secret"
        appSecretField.onEndEditing = { [weak self] in self?.onControlChanged() }
        appSecretField.frame = NSRect(x: 86, y: 2, width: 428, height: 24)
        directGroupView.addSubview(appSecretField)
        fsCard.addSubview(directGroupView)

        feishuStatusLabel.font = NSFont.systemFont(ofSize: 12)
        feishuStatusLabel.frame = NSRect(x: 16, y: 16, width: 364, height: 20)
        fsCard.addSubview(feishuStatusLabel)

        feishuAuthBtn.bezelStyle = .rounded
        feishuAuthBtn.target = self
        feishuAuthBtn.action = #selector(onAuthClicked)
        feishuAuthBtn.frame = NSRect(x: 388, y: 11, width: 142, height: 28)
        fsCard.addSubview(feishuAuthBtn)

        // WeChat Card
        let wxCard = makeCard(frame: NSRect(x: 8, y: 70, width: 548, height: 120))
        v.addSubview(wxCard)

        let wxTitle = makeLabel("微信本地只读采集（绝不代发、绝不改库）", size: 13, weight: .semibold)
        wxTitle.frame = NSRect(x: 16, y: 90, width: 340, height: 18)
        wxCard.addSubview(wxTitle)

        wechatEnableCheck.target = self
        wechatEnableCheck.action = #selector(onControlChanged)
        wechatEnableCheck.frame = NSRect(x: 16, y: 64, width: 480, height: 20)
        wxCard.addSubview(wechatEnableCheck)

        wechatStatusLabel.font = NSFont.systemFont(ofSize: 12)
        wechatStatusLabel.textColor = .secondaryLabelColor
        wechatStatusLabel.frame = NSRect(x: 16, y: 38, width: 516, height: 18)
        wxCard.addSubview(wechatStatusLabel)

        let openFDABtn = NSButton(title: "完全磁盘访问权限…", target: self, action: #selector(onOpenFDAClicked))
        openFDABtn.bezelStyle = .rounded
        openFDABtn.frame = NSRect(x: 16, y: 8, width: 158, height: 26)
        wxCard.addSubview(openFDABtn)

        wechatSetupBtn.bezelStyle = .rounded
        wechatSetupBtn.target = self
        wechatSetupBtn.action = #selector(onSetupWechatClicked)
        wechatSetupBtn.frame = NSRect(x: 182, y: 8, width: 124, height: 26)
        wxCard.addSubview(wechatSetupBtn)

        wechatSpinner.style = .spinning
        wechatSpinner.controlSize = .small
        wechatSpinner.isDisplayedWhenStopped = false
        wechatSpinner.frame = NSRect(x: 312, y: 13, width: 16, height: 16)
        wxCard.addSubview(wechatSpinner)

        wechatTestBtn.bezelStyle = .rounded
        wechatTestBtn.target = self
        wechatTestBtn.action = #selector(onTestWechatClicked)
        wechatTestBtn.frame = NSRect(x: 334, y: 8, width: 88, height: 26)
        wxCard.addSubview(wechatTestBtn)

        // Unified Historical Bootstrap Card
        let bootCard = makeCard(frame: NSRect(x: 8, y: 10, width: 548, height: 50))
        v.addSubview(bootCard)

        let bootTitle = makeLabel("历史冷启动", size: 13, weight: .semibold)
        bootTitle.frame = NSRect(x: 16, y: 15, width: 76, height: 18)
        bootCard.addSubview(bootTitle)

        let daysPrefix = makeLabel("回溯过去", size: 12, color: .secondaryLabelColor)
        daysPrefix.frame = NSRect(x: 96, y: 15, width: 54, height: 18)
        bootCard.addSubview(daysPrefix)

        bootstrapDaysField.alignment = .center
        bootstrapDaysField.placeholderString = "30"
        bootstrapDaysField.frame = NSRect(x: 152, y: 12, width: 48, height: 24)
        bootCard.addSubview(bootstrapDaysField)

        let daysSuffix = makeLabel("天（自动覆盖已启用源）", size: 12, color: .secondaryLabelColor)
        daysSuffix.frame = NSRect(x: 204, y: 15, width: 168, height: 18)
        bootCard.addSubview(daysSuffix)

        bootSpinner.style = .spinning
        bootSpinner.controlSize = .small
        bootSpinner.isDisplayedWhenStopped = false
        bootSpinner.frame = NSRect(x: 386, y: 16, width: 16, height: 16)
        bootCard.addSubview(bootSpinner)

        bootAllBtn.bezelStyle = .rounded
        bootAllBtn.target = self
        bootAllBtn.action = #selector(onBootAllClicked)
        bootAllBtn.frame = NSRect(x: 408, y: 10, width: 124, height: 28)
        bootCard.addSubview(bootAllBtn)

        return v
    }

    // MARK: Load & Save

    func selectInitialTab(needsModel: Bool, needsFeishu: Bool) {
        if needsModel {
            tabView.selectTabViewItem(at: 0)
        } else if needsFeishu {
            tabView.selectTabViewItem(at: 1)
        }
    }

    func reloadFromDisk() {
        isLoadingFromDisk = true
        defer { isLoadingFromDisk = false }
        let dotenv = loadDotEnv(at: projectRoot.appendingPathComponent(".env"))

        // Tab 1: Model
        let provider = (dotenv["BETTER_ME_PROVIDER"] ?? "openai_compat").trimmingCharacters(in: .whitespaces).lowercased()
        let base = (dotenv["BETTER_ME_BASE_URL"] ?? "").trimmingCharacters(in: .whitespaces)
        let model = (dotenv["BETTER_ME_MODEL"] ?? "").trimmingCharacters(in: .whitespaces)
        let isLocal = isTruthy(dotenv["BETTER_ME_IS_LOCAL_MODEL"])

        if provider == "anthropic" {
            presetPopup.selectItem(at: 2)
        } else if provider == "gemini" {
            presetPopup.selectItem(at: 3)
        } else if base.contains("deepseek") {
            presetPopup.selectItem(at: 0)
        } else if base.contains("openai.com") {
            presetPopup.selectItem(at: 1)
        } else if base.contains("11434") || isLocal {
            presetPopup.selectItem(at: 4)
        } else {
            presetPopup.selectItem(at: 5)
        }

        baseURLField.stringValue = base
        modelField.stringValue = model
        let resolvedKey = [
            dotenv["BETTER_ME_API_KEY"],
            dotenv["OPENAI_API_KEY"],
            dotenv["ANTHROPIC_API_KEY"],
            dotenv["GEMINI_API_KEY"],
        ].compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }.first { !$0.isEmpty } ?? ""
        apiKeyField.stringValue = resolvedKey
        apiKeyField.placeholderString = "必填：粘贴对应模型厂商 API Key"

        let thinkingVal = (dotenv["BETTER_ME_THINKING"] ?? "enabled").lowercased()
        thinkingCheck.state = (thinkingVal != "disabled" && thinkingVal != "false" && thinkingVal != "0") ? .on : .off
        let effortVal = (dotenv["BETTER_ME_REASONING_EFFORT"] ?? "").trimmingCharacters(in: .whitespaces).lowercased()
        if let eIdx = reasoningEffortValues.firstIndex(of: effortVal) {
            reasoningEffortPopup.selectItem(at: eIdx)
        } else {
            reasoningEffortPopup.selectItem(at: 1) // default to medium
        }
        onThinkingToggleChanged()
        webFetchCheck.state = isTruthy(dotenv["BETTER_ME_ENABLE_WEB_FETCH"]) ? .on : .off
        localModelCheck.state = isLocal ? .on : .off

        // Tab 2: Sources
        let relayURL = (dotenv["FEISHU_RELAY_URL"] ?? "").trimmingCharacters(in: .whitespaces)
        let appId = (dotenv["FEISHU_APP_ID"] ?? "").trimmingCharacters(in: .whitespaces)
        let useRelay = !relayURL.isEmpty || appId.isEmpty
        feishuModeControl.selectedSegment = useRelay ? 0 : 1
        relayURLField.stringValue = relayURL
        relaySecretField.stringValue = (dotenv["FEISHU_RELAY_SECRET"] ?? "").trimmingCharacters(in: .whitespaces)
        relaySecretField.placeholderString = "可选，若团队网关未设密钥请留空"
        appIdField.stringValue = appId
        appSecretField.stringValue = (dotenv["FEISHU_APP_SECRET"] ?? "").trimmingCharacters(in: .whitespaces)
        appSecretField.placeholderString = "输入飞书自建应用 App Secret"
        updateFeishuModeVisibility()

        let fsTokens = readJSONDict(at: stateDir.appendingPathComponent("feishu_tokens.json")) ?? [:]
        let fsAuth = !((fsTokens["access_token"] as? String) ?? "").isEmpty
            || !((fsTokens["refresh_token"] as? String) ?? "").isEmpty
        let fsUser = ((fsTokens["user_name"] as? String) ?? (fsTokens["open_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
        let minGranted = ((fsTokens["scope"] as? String) ?? "").contains("minutes:minutes.transcript:export")
        if fsAuth {
            feishuStatusLabel.stringValue = "● 已绑定 · \(fsUser.isEmpty ? "飞书账号" : fsUser)\(minGranted ? "（含妙记）" : "")"
            feishuStatusLabel.textColor = .systemGreen
            feishuAuthBtn.title = "重新授权飞书…"
        } else {
            feishuStatusLabel.stringValue = "○ 尚未绑定飞书（点击右侧按钮授权）"
            feishuStatusLabel.textColor = .systemOrange
            feishuAuthBtn.title = "去飞书授权…"
        }

        wechatEnableCheck.state = isTruthy(dotenv["BETTER_ME_WECHAT_ENABLED"]) ? .on : .off
        refreshWechatStatusLabel(dotenv: dotenv)

        if !isBootstrapping && !isAuthorizingFeishu && !isSettingUpWechat {
            footerStatusLabel.stringValue = "更改将自动保存并生效"
            footerStatusLabel.textColor = .secondaryLabelColor
        }
    }

    func refreshLiveStatusOnly() {
        let dotenv = loadDotEnv(at: projectRoot.appendingPathComponent(".env"))
        if !isAuthorizingFeishu {
            let fsTokens = readJSONDict(at: stateDir.appendingPathComponent("feishu_tokens.json")) ?? [:]
            let fsAuth = !((fsTokens["access_token"] as? String) ?? "").isEmpty
                || !((fsTokens["refresh_token"] as? String) ?? "").isEmpty
            let fsUser = ((fsTokens["user_name"] as? String) ?? (fsTokens["open_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            let minGranted = ((fsTokens["scope"] as? String) ?? "").contains("minutes:minutes.transcript:export")
            if fsAuth {
                feishuStatusLabel.stringValue = "● 已绑定 · \(fsUser.isEmpty ? "飞书账号" : fsUser)\(minGranted ? "（含妙记）" : "")"
                feishuStatusLabel.textColor = .systemGreen
                feishuAuthBtn.title = "重新授权飞书…"
            } else {
                feishuStatusLabel.stringValue = "○ 尚未绑定飞书（点击右侧按钮授权）"
                feishuStatusLabel.textColor = .systemOrange
                feishuAuthBtn.title = "去飞书授权…"
            }
        }
        refreshWechatStatusLabel(dotenv: dotenv)
        if !isBootstrapping && !isAuthorizingFeishu && !isSettingUpWechat {
            let snap = loadDigestProgressSnapshot(workspaceDir: workspaceDir, stateDir: stateDir)
            if let summary = snap.footerSummary {
                footerStatusLabel.stringValue = summary
                footerStatusLabel.textColor = snap.paused ? .systemOrange : .systemBlue
            }
        }
    }

    private func refreshWechatStatusLabel(dotenv: [String: String]) {
        if isSettingUpWechat { return }
        let fdaOK = hasFullDiskAccess()
        let wxSync = readJSONDict(at: stateDir.appendingPathComponent("wechat_sync_state.json")) ?? [:]
        let wxLast = shortTimeString(wxSync["last_sync_at"] as? String)
        if fdaOK {
            let syncInfo = wxLast.isEmpty ? "（首次请点「一键配置微信」）" : " · 最近同步 \(wxLast)"
            wechatStatusLabel.stringValue = "● 完全磁盘访问已授权\(syncInfo)"
            wechatStatusLabel.textColor = .systemGreen
        } else {
            wechatStatusLabel.stringValue = "○ 尚未授权完全磁盘访问（先点左侧按钮授权，再点「一键配置微信」）"
            wechatStatusLabel.textColor = .secondaryLabelColor
        }
    }

    private func updateFeishuModeVisibility() {
        let isRelay = feishuModeControl.selectedSegment == 0
        relayGroupView.isHidden = !isRelay
        directGroupView.isHidden = isRelay
    }

    private func currentSelectedProvider() -> String {
        let idx = max(0, min(presetPopup.indexOfSelectedItem, presets.count - 1))
        return presets[idx].provider
    }

    // MARK: Delegates & Auto-Save

    func controlTextDidEndEditing(_ obj: Notification) {
        onControlChanged()
    }

    func windowWillClose(_ notification: Notification) {
        // Flush any in-progress field edits immediately when closing the window
        window?.makeFirstResponder(nil)
        if let pending = pendingRestartWorkItem {
            pending.cancel()
            pendingRestartWorkItem = nil
            _ = persistSettingsIfChanged(scheduleRestart: false)
            onSaveAndRestart?()
        } else if persistSettingsIfChanged(scheduleRestart: false) {
            onSaveAndRestart?()
        }
    }

    @objc private func onControlChanged() {
        guard !isLoadingFromDisk else { return }
        _ = persistSettingsIfChanged(scheduleRestart: true)
    }

    // MARK: Actions

    @objc private func onPresetChanged() {
        let idx = presetPopup.indexOfSelectedItem
        guard idx >= 0 && idx < presets.count else { return }
        let p = presets[idx]
        if !p.baseURL.isEmpty { baseURLField.stringValue = p.baseURL }
        if !p.model.isEmpty { modelField.stringValue = p.model }
        localModelCheck.state = p.isLocal ? .on : .off
        testLLMResultLabel.stringValue = ""
        onControlChanged()
    }

    @objc private func onFeishuModeChanged() {
        updateFeishuModeVisibility()
        onControlChanged()
    }

    @objc private func onThinkingToggleChanged() {
        reasoningEffortPopup.isEnabled = (thinkingCheck.state == .on)
        onControlChanged()
    }

    @objc private func onTestLLMClicked() {
        window?.makeFirstResponder(nil)
        _ = persistSettingsIfChanged(scheduleRestart: true)
        testLLMButton.isEnabled = false
        testLLMResultLabel.stringValue = "正在连接测试..."
        testLLMResultLabel.textColor = .secondaryLabelColor
        let provider = currentSelectedProvider()
        let baseURL = baseURLField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let model = modelField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let apiKey = apiKeyField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let isLocal = (localModelCheck.state == .on)
        let thinking = (thinkingCheck.state == .on)
        let eIdx = max(0, min(reasoningEffortPopup.indexOfSelectedItem, reasoningEffortValues.count - 1))
        let effort = thinking ? reasoningEffortValues[eIdx] : ""
        onTestLLM?(provider, model, baseURL, apiKey, isLocal, thinking, effort) { [weak self] ok, msg in
            DispatchQueue.main.async {
                self?.testLLMButton.isEnabled = true
                self?.testLLMResultLabel.stringValue = msg
                self?.testLLMResultLabel.textColor = ok ? .systemGreen : .systemRed
            }
        }
    }

    @objc private func onTestWechatClicked() {
        guard !isSettingUpWechat else { return }
        window?.makeFirstResponder(nil)
        _ = persistSettingsIfChanged(scheduleRestart: true)
        wechatTestBtn.isEnabled = false
        wechatStatusLabel.stringValue = "正在检测本地微信可读状态..."
        wechatStatusLabel.textColor = .secondaryLabelColor
        onTestWechat? { [weak self] ok, msg in
            DispatchQueue.main.async {
                self?.wechatTestBtn.isEnabled = true
                self?.wechatStatusLabel.stringValue = msg
                self?.wechatStatusLabel.textColor = ok ? .systemGreen : .systemOrange
            }
        }
    }

    @objc private func onSetupWechatClicked() {
        guard !isSettingUpWechat else { return }
        window?.makeFirstResponder(nil)

        if !hasFullDiskAccess() {
            let alert = NSAlert()
            alert.messageText = "请先授予「完全磁盘访问权限」"
            alert.informativeText = "读取本机微信聊天记录需要 macOS「完全磁盘访问权限」（绝不代发、绝不修改微信原库）。\n\n请在即将打开的系统设置中勾选 Better Me，然后重启 Better Me 再点「一键配置微信」。"
            alert.addButton(withTitle: "去系统设置授权")
            alert.addButton(withTitle: "取消")
            if alert.runModal() == .alertFirstButtonReturn {
                onOpenFDAClicked()
            }
            return
        }

        let confirm = NSAlert()
        confirm.messageText = "开始一键配置微信只读接入"
        confirm.informativeText = "全程无需打开终端，也无需关闭系统保护（SIP）：\n\n1. 自动检查并安装本地同步组件（如尚未安装）；\n2. 如尚未获取本机只读密钥，会短暂弹出一个临时微信登录窗口，请用手机扫码或确认登录一次；\n3. 捕获成功后自动关闭临时窗口，并完成首次本地解密同步。"
        confirm.addButton(withTitle: "开始配置")
        confirm.addButton(withTitle: "取消")
        guard confirm.runModal() == .alertFirstButtonReturn else { return }

        if wechatEnableCheck.state != .on {
            wechatEnableCheck.state = .on
        }
        _ = persistSettingsIfChanged(scheduleRestart: false)

        isSettingUpWechat = true
        wechatSetupBtn.isEnabled = false
        wechatSetupBtn.title = "配置中…"
        wechatTestBtn.isEnabled = false
        wechatSpinner.startAnimation(nil)
        footerSpinner.startAnimation(nil)
        wechatStatusLabel.stringValue = "↻ 正在自动配置（如弹出临时微信窗口，请扫码/确认登录一次）…"
        wechatStatusLabel.textColor = .systemBlue
        footerStatusLabel.stringValue = "正在自动配置微信只读接入（最长约 3 分钟）…"
        footerStatusLabel.textColor = .systemBlue

        onSetupWechat? { [weak self] ok, msg in
            DispatchQueue.main.async {
                guard let self else { return }
                self.isSettingUpWechat = false
                self.wechatSetupBtn.isEnabled = true
                self.wechatSetupBtn.title = "一键配置微信"
                self.wechatTestBtn.isEnabled = true
                self.wechatSpinner.stopAnimation(nil)
                if !self.isBootstrapping && !self.isAuthorizingFeishu {
                    self.footerSpinner.stopAnimation(nil)
                }
                self.wechatStatusLabel.stringValue = ok ? "● \(msg)" : "✗ \(msg.components(separatedBy: .newlines).first ?? msg)"
                self.wechatStatusLabel.textColor = ok ? .systemGreen : .systemOrange
                self.footerStatusLabel.stringValue = ok ? "● 微信配置完成，后台服务已刷新" : "✗ 微信配置未完成，请查看提示"
                self.footerStatusLabel.textColor = ok ? .systemGreen : .systemOrange
                if ok {
                    self.onSaveAndRestart?()
                } else {
                    let errAlert = NSAlert()
                    errAlert.alertStyle = .warning
                    errAlert.messageText = "微信一键配置未完成"
                    errAlert.informativeText = msg
                    errAlert.addButton(withTitle: "知道了")
                    errAlert.runModal()
                }
            }
        }
    }

    @discardableResult
    private func persistSettingsIfChanged(scheduleRestart: Bool) -> Bool {
        let envURL = projectRoot.appendingPathComponent(".env")
        let exampleURL = projectRoot.appendingPathComponent(".env.example")
        let existing = loadDotEnv(at: envURL)

        let thinkingOn = (thinkingCheck.state == .on)
        let eIdx = max(0, min(reasoningEffortPopup.indexOfSelectedItem, reasoningEffortValues.count - 1))
        let effortVal = thinkingOn ? reasoningEffortValues[eIdx] : ""
        var updates: [String: String] = [
            "BETTER_ME_PROVIDER": currentSelectedProvider(),
            "BETTER_ME_BASE_URL": baseURLField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines),
            "BETTER_ME_MODEL": modelField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines),
            "BETTER_ME_THINKING": thinkingOn ? "enabled" : "disabled",
            "BETTER_ME_REASONING_EFFORT": effortVal,
            "BETTER_ME_ENABLE_WEB_FETCH": (webFetchCheck.state == .on) ? "true" : "false",
            "BETTER_ME_IS_LOCAL_MODEL": (localModelCheck.state == .on) ? "true" : "false",
            "BETTER_ME_WECHAT_ENABLED": (wechatEnableCheck.state == .on) ? "true" : "false",
            "BETTER_ME_API_KEY": apiKeyField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines),
        ]

        if feishuModeControl.selectedSegment == 0 {
            updates["FEISHU_RELAY_URL"] = relayURLField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            updates["FEISHU_RELAY_SECRET"] = relaySecretField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        } else {
            let newAppId = appIdField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            let newAppSecret = appSecretField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            updates["FEISHU_APP_ID"] = newAppId
            updates["FEISHU_APP_SECRET"] = newAppSecret
            if !newAppId.isEmpty {
                updates["FEISHU_RELAY_URL"] = ""
            }
        }

        // Skip writing & restarting if nothing actually changed
        let envExists = FileManager.default.fileExists(atPath: envURL.path)
        let changed = !envExists || updates.contains { key, newVal in
            let oldVal = (existing[key] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return oldVal != newVal
        }
        if !changed { return false }

        do {
            try saveDotEnvUpdates(at: envURL, exampleURL: exampleURL, updates: updates)
            if scheduleRestart {
                pendingRestartWorkItem?.cancel()
                if !isBootstrapping && !isAuthorizingFeishu && !isSettingUpWechat {
                    footerStatusLabel.stringValue = "● 已自动保存，正在生效..."
                    footerStatusLabel.textColor = .systemBlue
                }
                let item = DispatchWorkItem { [weak self] in
                    guard let self else { return }
                    self.pendingRestartWorkItem = nil
                    self.onSaveAndRestart?()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { [weak self] in
                        guard let self, !self.isBootstrapping, !self.isAuthorizingFeishu, !self.isSettingUpWechat else { return }
                        self.footerStatusLabel.stringValue = "● 配置已自动保存并生效"
                        self.footerStatusLabel.textColor = .systemGreen
                    }
                }
                pendingRestartWorkItem = item
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.5, execute: item)
            } else if !isBootstrapping && !isAuthorizingFeishu && !isSettingUpWechat {
                footerStatusLabel.stringValue = "● 已自动保存"
                footerStatusLabel.textColor = .systemGreen
            }
            return true
        } catch {
            footerStatusLabel.stringValue = "自动保存失败：\(error.localizedDescription)"
            footerStatusLabel.textColor = .systemRed
            return false
        }
    }

    @objc private func onAuthClicked() {
        window?.makeFirstResponder(nil)
        if persistSettingsIfChanged(scheduleRestart: false) {
            onSaveAndRestart?()
        }
        isAuthorizingFeishu = true
        feishuAuthBtn.isEnabled = false
        feishuAuthBtn.title = "等待授权中…"
        feishuStatusLabel.stringValue = "↻ 请在打开的浏览器中确认飞书授权…"
        feishuStatusLabel.textColor = .systemBlue
        footerSpinner.startAnimation(nil)
        footerStatusLabel.stringValue = "正在等待飞书授权回调…"
        footerStatusLabel.textColor = .systemBlue

        onFeishuAuth? { [weak self] ok, msg in
            DispatchQueue.main.async {
                guard let self else { return }
                self.isAuthorizingFeishu = false
                self.feishuAuthBtn.isEnabled = true
                if !self.isBootstrapping && !self.isSettingUpWechat { self.footerSpinner.stopAnimation(nil) }
                self.refreshLiveStatusOnly()
                self.footerStatusLabel.stringValue = ok ? "● \(msg)" : "✗ \(msg)"
                self.footerStatusLabel.textColor = ok ? .systemGreen : .systemOrange
            }
        }
    }

    @objc private func onBootAllClicked() {
        guard !isBootstrapping else { return }
        window?.makeFirstResponder(nil)
        if persistSettingsIfChanged(scheduleRestart: false) {
            onSaveAndRestart?()
        }
        let raw = bootstrapDaysField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let parsed = Int(raw) ?? 30
        let days = max(1, min(365, parsed))
        bootstrapDaysField.stringValue = "\(days)"

        isBootstrapping = true
        bootAllBtn.isEnabled = false
        bootAllBtn.title = "拉取历史中…"
        bootstrapDaysField.isEnabled = false
        bootSpinner.startAnimation(nil)
        footerSpinner.startAnimation(nil)
        footerStatusLabel.stringValue = "正在拉取近 \(days) 天历史记录入队（拉完后后台由近及远分批消化，实时消息优先插队）…"
        footerStatusLabel.textColor = .systemBlue

        onBootstrapAll?(days) { [weak self] ok, msg in
            DispatchQueue.main.async {
                guard let self else { return }
                self.isBootstrapping = false
                self.bootAllBtn.isEnabled = true
                self.bootAllBtn.title = "开始历史冷启动"
                self.bootstrapDaysField.isEnabled = true
                self.bootSpinner.stopAnimation(nil)
                if !self.isAuthorizingFeishu && !self.isSettingUpWechat { self.footerSpinner.stopAnimation(nil) }
                self.refreshLiveStatusOnly()
                self.footerStatusLabel.stringValue = ok ? "● \(msg)" : "✗ \(msg)"
                self.footerStatusLabel.textColor = ok ? .systemGreen : .systemOrange
            }
        }
    }
    @objc private func onOpenFeishuClicked() { _ = openFeishuApp() }
    @objc private func onOpenLogsClicked() {
        if let handler = onOpenActivityLog {
            handler()
        } else {
            NSWorkspace.shared.open(logsDir)
        }
    }
    @objc private func onOpenFDAClicked() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(url)
        }
    }
}

// MARK: - Native Background Activity & Log Viewer Window

private enum ActivityKind: String {
    case wake
    case chat
    case delivery
    case feedback

    var badgeText: String {
        switch self {
        case .wake: return "唤醒"
        case .chat: return "对话"
        case .delivery: return "推送"
        case .feedback: return "反馈"
        }
    }

    var badgeColor: NSColor {
        switch self {
        case .wake: return NSColor.systemBlue
        case .chat: return NSColor.systemGreen
        case .delivery: return NSColor.systemOrange
        case .feedback: return NSColor.systemPurple
        }
    }
}

private struct ActivityToolStep {
    let step: Int
    let tool: String
    let ok: Bool
    let detail: String
}

private struct ActivityEntry {
    let id: String
    let timestamp: String
    let displayTime: String
    let kind: ActivityKind
    let title: String
    let subtitle: String
    let preview: String
    let isQuiet: Bool
    let searchBlob: String
    let detailSections: [(String, String)]
    let toolSteps: [ActivityToolStep]
    let fallbackTools: [String]
    let filesModified: [String]
    let outboxActions: [String]
    let bodyText: String
    let tokenTotal: Int
    let tokenCached: Int
    let tokenInput: Int
    let tokenOutput: Int
}

private struct TokenUsageBucket {
    var calls: Int = 0
    var cachedInput: Int = 0
    var input: Int = 0
    var output: Int = 0
    var reasoning: Int = 0
    var total: Int = 0

    mutating func add(cached: Int, inp: Int, out: Int, reason: Int, tot: Int) {
        calls += 1
        cachedInput += cached
        input += inp
        output += out
        reasoning += reason
        total += tot
    }
}

private struct TokenUsageSummary {
    var today = TokenUsageBucket()
    var last7d = TokenUsageBucket()
    var total = TokenUsageBucket()
}

private func parseISODate(_ raw: String) -> Date? {
    let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.isEmpty { return nil }
    let f1 = ISO8601DateFormatter()
    f1.formatOptions = [.withInternetDateTime]
    if let d = f1.date(from: s) { return d }
    let f2 = ISO8601DateFormatter()
    f2.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return f2.date(from: s)
}

private func loadTokenUsageSummary(workspaceDir: URL) -> TokenUsageSummary {
    var summary = TokenUsageSummary()
    let telDir = workspaceDir.appendingPathComponent("telemetry", isDirectory: true)
    let cal = Calendar.current
    let now = Date()
    let todayStart = cal.startOfDay(for: now)
    let sevenDayStart = cal.date(byAdding: .day, value: -6, to: todayStart) ?? todayStart

    let files: [(String, Bool)] = [
        ("runs.jsonl", false),
        ("chat_history.jsonl", true),
    ]

    for (fname, assistantOnly) in files {
        let url = telDir.appendingPathComponent(fname)
        guard let text = try? String(contentsOf: url, encoding: .utf8) else { continue }
        for line in text.split(separator: "\n", omittingEmptySubsequences: true) {
            guard let data = line.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
            if assistantOnly, (obj["role"] as? String) != "assistant" { continue }
            guard let usage = obj["usage"] as? [String: Any], !usage.isEmpty else { continue }
            let cached = (usage["cached_input_tokens"] as? Int) ?? 0
            let inp = (usage["input_tokens"] as? Int) ?? 0
            let out = (usage["output_tokens"] as? Int) ?? 0
            let reason = (usage["reasoning_tokens"] as? Int) ?? 0
            let tot = ((usage["total_tokens"] as? Int) ?? 0) > 0 ? ((usage["total_tokens"] as? Int) ?? 0) : (cached + inp + out)
            if tot <= 0 && (cached + inp + out) <= 0 { continue }

            summary.total.add(cached: cached, inp: inp, out: out, reason: reason, tot: tot)
            if let ts = obj["timestamp"] as? String, let dt = parseISODate(ts) {
                if cal.isDate(dt, inSameDayAs: now) {
                    summary.today.add(cached: cached, inp: inp, out: out, reason: reason, tot: tot)
                }
                if dt >= sevenDayStart {
                    summary.last7d.add(cached: cached, inp: inp, out: out, reason: reason, tot: tot)
                }
            }
        }
    }
    return summary
}

private func formatDisplayTimestamp(_ iso: String) -> String {
    let s = iso.trimmingCharacters(in: .whitespacesAndNewlines).replacingOccurrences(of: "T", with: " ")
    if s.count >= 19 {
        return String(s.dropFirst(5).prefix(14)) // MM-dd HH:mm:ss
    }
    if s.count >= 16 {
        return String(s.dropFirst(5).prefix(11))
    }
    return s
}

private func humanizeTrigger(_ trigger: String, mutated: Bool, inboxCount: Int) -> String {
    if trigger == "inbox_event" { return "实时新消息触发" }
    if trigger == "bootstrap_digest" { return "历史冷启动消化" }
    if trigger == "chat_digest" { return "对话沉淀" }
    if trigger == "heartbeat" {
        return (!mutated && inboxCount == 0) ? "定时心跳（静默）" : "定时心跳"
    }
    if trigger == "manual" { return "手动唤醒" }
    if trigger.hasPrefix("feishu_bootstrap_") { return "飞书冷启动 (\(trigger.replacingOccurrences(of: "feishu_bootstrap_", with: "")))" }
    if trigger.hasPrefix("wechat_bootstrap_") { return "微信冷启动 (\(trigger.replacingOccurrences(of: "wechat_bootstrap_", with: "")))" }
    if trigger.hasPrefix("async_worker:") { return "异步后台分身" }
    return trigger.isEmpty ? "后台唤醒" : trigger
}

private func humanizeOutboxKind(_ kind: String) -> String {
    switch kind {
    case "deliverable", "briefing": return "成品交付"
    case "decision": return "待拍板"
    case "physical_handoff": return "线下/人工交接"
    case "missing_tool": return "能力缺口"
    case "external_action_approval": return "外发待批草稿"
    default: return kind.isEmpty ? "通知" : kind
    }
}

private func formatTokenCount(_ n: Int) -> String {
    if n >= 1_000_000 { return String(format: "%.2fM", Double(n) / 1_000_000.0) }
    if n >= 1_000 { return String(format: "%.1fk", Double(n) / 1_000.0) }
    return "\(n)"
}

private func formatDurationMs(_ ms: Int) -> String {
    if ms <= 0 { return "-" }
    if ms < 1000 { return "\(ms)ms" }
    let sec = Double(ms) / 1000.0
    if sec < 60 { return String(format: "%.1fs", sec) }
    let mins = Int(sec) / 60
    let rem = sec - Double(mins * 60)
    return String(format: "%dm%.0fs", mins, rem)
}

private func readTailLines(at url: URL, maxBytes: Int = 262_144) -> [String] {
    guard let fh = try? FileHandle(forReadingFrom: url) else { return [] }
    defer { try? fh.close() }
    let size = fh.seekToEndOfFile()
    let offset = size > UInt64(maxBytes) ? (size - UInt64(maxBytes)) : 0
    fh.seek(toFileOffset: offset)
    let data = fh.readDataToEndOfFile()
    let text = String(decoding: data, as: UTF8.self)
    var lines = text.components(separatedBy: .newlines)
    if offset > 0 && !lines.isEmpty {
        lines.removeFirst() // Drop potentially partial first line
    }
    return lines.filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
}

private func readTailText(at url: URL, maxBytes: Int = 163_840) -> String {
    guard let fh = try? FileHandle(forReadingFrom: url) else { return "" }
    defer { try? fh.close() }
    let size = fh.seekToEndOfFile()
    let offset = size > UInt64(maxBytes) ? (size - UInt64(maxBytes)) : 0
    fh.seek(toFileOffset: offset)
    let data = fh.readDataToEndOfFile()
    var text = String(decoding: data, as: UTF8.self)
    if offset > 0, let nl = text.firstIndex(of: "\n") {
        text = "…（较早日志已省略，点击右上角「打开日志目录」可查看完整文件）\n" + String(text[text.index(after: nl)...])
    }
    return text
}

private func parseToolSteps(from dict: [String: Any]) -> [ActivityToolStep] {
    guard let arr = dict["tool_steps"] as? [[String: Any]] else { return [] }
    return arr.compactMap { row in
        guard let tool = row["tool"] as? String else { return nil }
        let step = (row["step"] as? Int) ?? 0
        let ok = (row["ok"] as? Bool) ?? true
        let detail = (row["detail"] as? String) ?? ""
        return ActivityToolStep(step: step, tool: tool, ok: ok, detail: detail)
    }
}

private func loadActivityEntries(workspaceDir: URL, maxEntries: Int = 300) -> [ActivityEntry] {
    let telDir = workspaceDir.appendingPathComponent("telemetry", isDirectory: true)
    var entries: [ActivityEntry] = []

    // 1. runs.jsonl (Wakeups & Async Workers)
    let runsLines = readTailLines(at: telDir.appendingPathComponent("runs.jsonl"), maxBytes: 524_288)
    for (idx, line) in runsLines.enumerated() {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
        let ts = (obj["timestamp"] as? String) ?? ""
        let trigger = (obj["trigger"] as? String) ?? "wake"
        let model = (obj["model"] as? String) ?? ""
        let thinking = (obj["thinking"] as? String) ?? ""
        let effort = (obj["reasoning_effort"] as? String) ?? ""
        let steps = (obj["steps_used"] as? Int) ?? 0
        let compactions = (obj["compactions"] as? Int) ?? 0
        let durationMs = (obj["duration_ms"] as? Int) ?? 0
        let inboxCnt = (obj["inbox_count"] as? Int) ?? 0
        let remInbox = (obj["remaining_inbox_count"] as? Int) ?? 0
        let chatCnt = (obj["undigested_chat_count"] as? Int) ?? 0
        let mutated = (obj["mutated_workspace"] as? Bool) ?? false
        let summary = ((obj["summary"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let toolsCalled = (obj["tools_called"] as? [String]) ?? []
        let toolSteps = parseToolSteps(from: obj)
        let filesMod = (obj["files_modified"] as? [String]) ?? []
        let outboxActs = (obj["outbox_actions"] as? [String]) ?? []
        let usage = (obj["usage"] as? [String: Any]) ?? [:]
        let tokCached = (usage["cached_input_tokens"] as? Int) ?? 0
        let tokIn = (usage["input_tokens"] as? Int) ?? 0
        let tokOut = (usage["output_tokens"] as? Int) ?? 0
        let tokReason = (usage["reasoning_tokens"] as? Int) ?? 0
        let tokTotal = (usage["total_tokens"] as? Int) ?? (tokCached + tokIn + tokOut)

        let trigLabel = humanizeTrigger(trigger, mutated: mutated, inboxCount: inboxCnt)
        var titleParts = [trigLabel]
        if inboxCnt > 0 { titleParts.append("inbox \(inboxCnt)") }
        if chatCnt > 0 { titleParts.append("对话 \(chatCnt)") }
        let title = titleParts.joined(separator: " · ")

        var subParts: [String] = []
        subParts.append("\(steps) 步 · \(formatDurationMs(durationMs))")
        if !filesMod.isEmpty {
            subParts.append("改 \(filesMod.count) 文件")
        } else if mutated {
            subParts.append("已更新状态")
        } else {
            subParts.append("无改动")
        }
        if !toolsCalled.isEmpty { subParts.append("\(toolsCalled.count) 次工具") }
        if tokTotal > 0 { subParts.append("Token \(formatTokenCount(tokTotal))") }

        let firstLine = summary.components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .first { !$0.isEmpty } ?? "（无小结）"

        var meta: [(String, String)] = [
            ("时间", ts),
            ("触发类型", "\(trigLabel) (\(trigger))"),
            ("模型", model + (thinking == "enabled" ? " · 思考(\(effort.isEmpty ? "on" : effort))" : "")),
            ("执行统计", "\(steps) 步 · 耗时 \(formatDurationMs(durationMs)) · 压缩 \(compactions) 次 · 工作区改动：\(mutated ? "是" : "否")"),
            ("输入上下文", "inbox \(inboxCnt) 条（剩余 \(remInbox)）· 待消化对话 \(chatCnt) 条"),
        ]
        if tokTotal > 0 {
            meta.append(("Token 消耗", "总计 \(formatTokenCount(tokTotal))（缓存输入 \(formatTokenCount(tokCached)) / 新增输入 \(formatTokenCount(tokIn)) / 输出 \(formatTokenCount(tokOut))\(tokReason > 0 ? " / 思考 \(formatTokenCount(tokReason))" : "")）"))
        }

        let blob = [title, trigger, summary, filesMod.joined(separator: " "), toolsCalled.joined(separator: " "), toolSteps.map { $0.detail }.joined(separator: " ")].joined(separator: " ").lowercased()
        entries.append(ActivityEntry(
            id: "run-\(ts)-\(idx)",
            timestamp: ts,
            displayTime: formatDisplayTimestamp(ts),
            kind: .wake,
            title: title,
            subtitle: subParts.joined(separator: " · "),
            preview: String(firstLine.prefix(120)),
            isQuiet: (trigger == "heartbeat" && !mutated && inboxCnt == 0),
            searchBlob: blob,
            detailSections: meta,
            toolSteps: toolSteps,
            fallbackTools: toolsCalled,
            filesModified: filesMod,
            outboxActions: outboxActs,
            bodyText: summary.isEmpty ? "（本轮未返回文本小结）" : summary,
            tokenTotal: tokTotal,
            tokenCached: tokCached,
            tokenInput: tokIn,
            tokenOutput: tokOut
        ))
    }

    // 2. chat_history.jsonl (Pair user + assistant turns into one interactive chat entry)
    let chatLines = readTailLines(at: telDir.appendingPathComponent("chat_history.jsonl"), maxBytes: 262_144)
    var pendingUser: [String: Any]?
    for (idx, line) in chatLines.enumerated() {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
        let role = (obj["role"] as? String) ?? ""
        if role == "user" {
            pendingUser = obj
            continue
        }
        guard role == "assistant" else { continue }

        let ts = (obj["timestamp"] as? String) ?? (pendingUser?["timestamp"] as? String) ?? ""
        let channel = (obj["channel"] as? String) ?? (pendingUser?["channel"] as? String) ?? "chat"
        let channelLabel = (channel == "feishu") ? "飞书对话" : (channel == "cli" ? "终端对话" : "实时对话(\(channel))")
        let userText = ((pendingUser?["content"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let replyText = ((obj["content"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        pendingUser = nil

        let steps = (obj["steps_used"] as? Int) ?? 0
        let durationMs = (obj["duration_ms"] as? Int) ?? 0
        let toolsCalled = (obj["tools_called"] as? [String]) ?? []
        let toolSteps = parseToolSteps(from: obj)
        let filesMod = (obj["files_modified"] as? [String]) ?? []
        let outboxActs = (obj["outbox_actions"] as? [String]) ?? []
        let usage = (obj["usage"] as? [String: Any]) ?? [:]
        let tokCached = (usage["cached_input_tokens"] as? Int) ?? 0
        let tokIn = (usage["input_tokens"] as? Int) ?? 0
        let tokOut = (usage["output_tokens"] as? Int) ?? 0
        let tokTotal = (usage["total_tokens"] as? Int) ?? (tokCached + tokIn + tokOut)

        let qShort = userText.replacingOccurrences(of: "\n", with: " ")
        let title = qShort.isEmpty ? channelLabel : "\(channelLabel)：\(String(qShort.prefix(42)))"
        var subParts = ["\(steps) 步 · \(formatDurationMs(durationMs))"]
        if !toolsCalled.isEmpty { subParts.append("\(toolsCalled.count) 次工具") }
        if !filesMod.isEmpty { subParts.append("改 \(filesMod.count) 文件") }
        if tokTotal > 0 { subParts.append("Token \(formatTokenCount(tokTotal))") }

        var meta: [(String, String)] = [
            ("时间", ts),
            ("渠道", channelLabel),
            ("执行统计", "\(steps) 步 · 耗时 \(formatDurationMs(durationMs))"),
        ]
        if tokTotal > 0 {
            meta.append(("Token 消耗", "总计 \(formatTokenCount(tokTotal))（缓存输入 \(formatTokenCount(tokCached)) / 新增输入 \(formatTokenCount(tokIn)) / 输出 \(formatTokenCount(tokOut))）"))
        }

        let body = (userText.isEmpty ? "" : "【我】\n\(userText)\n\n") + "【Better Me】\n\(replyText)"
        let blob = [title, userText, replyText, filesMod.joined(separator: " "), toolsCalled.joined(separator: " "), toolSteps.map { $0.detail }.joined(separator: " ")].joined(separator: " ").lowercased()
        entries.append(ActivityEntry(
            id: "chat-\(ts)-\(idx)",
            timestamp: ts,
            displayTime: formatDisplayTimestamp(ts),
            kind: .chat,
            title: title,
            subtitle: subParts.joined(separator: " · "),
            preview: String(replyText.replacingOccurrences(of: "\n", with: " ").prefix(120)),
            isQuiet: false,
            searchBlob: blob,
            detailSections: meta,
            toolSteps: toolSteps,
            fallbackTools: toolsCalled,
            filesModified: filesMod,
            outboxActions: outboxActs,
            bodyText: body,
            tokenTotal: tokTotal,
            tokenCached: tokCached,
            tokenInput: tokIn,
            tokenOutput: tokOut
        ))
    }

    // 3. deliveries.jsonl (Outbox notifications delivered)
    let delivLines = readTailLines(at: telDir.appendingPathComponent("deliveries.jsonl"), maxBytes: 262_144)
    for (idx, line) in delivLines.enumerated() {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
        let ts = (obj["timestamp"] as? String) ?? ""
        let items = (obj["items"] as? [[String: Any]]) ?? []
        for (j, it) in items.enumerated() {
            let titleText = (it["title"] as? String) ?? "推送通知"
            let kind = (it["kind"] as? String) ?? ""
            let urgency = (it["urgency"] as? String) ?? "normal"
            let channels = (it["channels"] as? [String]) ?? []
            let body = (it["body"] as? String) ?? ""
            let chHuman = channels.map { ch -> String in
                if ch == "feishu_dm" { return "飞书" }
                if ch == "macos" { return "桌面" }
                if ch == "webhook" { return "Webhook" }
                return ch
            }.filter { $0 != "local" }.joined(separator: " + ")
            let chStr = chHuman.isEmpty ? "本地" : chHuman

            let meta: [(String, String)] = [
                ("时间", ts),
                ("推送类型", "\(humanizeOutboxKind(kind)) (\(kind)) · 紧急度：\(urgency)"),
                ("送达渠道", chStr),
                ("Outbox ID", (it["id"] as? String) ?? "-"),
            ]
            let blob = [titleText, kind, chStr, body].joined(separator: " ").lowercased()
            entries.append(ActivityEntry(
                id: "deliv-\(ts)-\(idx)-\(j)",
                timestamp: ts,
                displayTime: formatDisplayTimestamp(ts),
                kind: .delivery,
                title: "[\(humanizeOutboxKind(kind))] \(titleText)",
                subtitle: "已送达：\(chStr)",
                preview: String(body.replacingOccurrences(of: "\n", with: " ").prefix(120)),
                isQuiet: false,
                searchBlob: blob,
                detailSections: meta,
                toolSteps: [],
                fallbackTools: [],
                filesModified: [],
                outboxActions: [],
                bodyText: body,
                tokenTotal: 0,
                tokenCached: 0,
                tokenInput: 0,
                tokenOutput: 0
            ))
        }
    }

    // 4. feedback.jsonl (User reactions / feedback)
    let fbLines = readTailLines(at: telDir.appendingPathComponent("feedback.jsonl"), maxBytes: 131_072)
    for (idx, line) in fbLines.enumerated() {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
        let ts = (obj["timestamp"] as? String) ?? ""
        let action = (obj["action"] as? String) ?? ""
        let titleText = (obj["title"] as? String) ?? "提醒反馈"
        let note = (obj["note"] as? String) ?? ""
        let implicit = (obj["implicit"] as? Bool) ?? false
        let related = (obj["related_thread"] as? String) ?? ""

        let meta: [(String, String)] = [
            ("时间", ts),
            ("反馈动作", "\(action)（\(implicit ? "对话隐式闭环" : "显式反馈")）"),
            ("关联事项", related.isEmpty ? "-" : related),
            ("Outbox ID", (obj["outbox_id"] as? String) ?? "-"),
        ]
        let blob = [titleText, action, note, related].joined(separator: " ").lowercased()
        entries.append(ActivityEntry(
            id: "fb-\(ts)-\(idx)",
            timestamp: ts,
            displayTime: formatDisplayTimestamp(ts),
            kind: .feedback,
            title: "[\(action)] \(titleText)",
            subtitle: implicit ? "隐式闭环" : "用户反馈",
            preview: String(note.replacingOccurrences(of: "\n", with: " ").prefix(120)),
            isQuiet: false,
            searchBlob: blob,
            detailSections: meta,
            toolSteps: [],
            fallbackTools: [],
            filesModified: [],
            outboxActions: [],
            bodyText: note.isEmpty ? titleText : note,
            tokenTotal: 0,
            tokenCached: 0,
            tokenInput: 0,
            tokenOutput: 0
        ))
    }

    entries.sort { $0.timestamp > $1.timestamp }
    if entries.count > maxEntries {
        return Array(entries.prefix(maxEntries))
    }
    return entries
}

private final class ActivityRowCellView: NSTableCellView {
    private let badgeView = NSView()
    private let badgeLabel = NSTextField(labelWithString: "")
    private let timeLabel = NSTextField(labelWithString: "")
    private let titleLabel = NSTextField(labelWithString: "")
    private let subLabel = NSTextField(labelWithString: "")
    private let previewLabel = NSTextField(labelWithString: "")

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true

        badgeView.wantsLayer = true
        badgeView.layer?.cornerRadius = 4
        badgeView.translatesAutoresizingMaskIntoConstraints = false
        addSubview(badgeView)

        badgeLabel.font = NSFont.systemFont(ofSize: 10, weight: .semibold)
        badgeLabel.textColor = .white
        badgeLabel.alignment = .center
        badgeLabel.translatesAutoresizingMaskIntoConstraints = false
        badgeView.addSubview(badgeLabel)

        timeLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        timeLabel.textColor = .secondaryLabelColor
        timeLabel.translatesAutoresizingMaskIntoConstraints = false
        addSubview(timeLabel)

        titleLabel.font = NSFont.systemFont(ofSize: 12.5, weight: .semibold)
        titleLabel.textColor = .labelColor
        titleLabel.lineBreakMode = .byTruncatingTail
        titleLabel.translatesAutoresizingMaskIntoConstraints = false
        addSubview(titleLabel)

        subLabel.font = NSFont.systemFont(ofSize: 11, weight: .regular)
        subLabel.textColor = .secondaryLabelColor
        subLabel.lineBreakMode = .byTruncatingTail
        subLabel.translatesAutoresizingMaskIntoConstraints = false
        addSubview(subLabel)

        previewLabel.font = NSFont.systemFont(ofSize: 11, weight: .regular)
        previewLabel.textColor = .tertiaryLabelColor
        previewLabel.lineBreakMode = .byTruncatingTail
        previewLabel.translatesAutoresizingMaskIntoConstraints = false
        addSubview(previewLabel)

        NSLayoutConstraint.activate([
            badgeView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            badgeView.topAnchor.constraint(equalTo: topAnchor, constant: 8),
            badgeView.widthAnchor.constraint(equalToConstant: 36),
            badgeView.heightAnchor.constraint(equalToConstant: 17),

            badgeLabel.centerXAnchor.constraint(equalTo: badgeView.centerXAnchor),
            badgeLabel.centerYAnchor.constraint(equalTo: badgeView.centerYAnchor),

            timeLabel.leadingAnchor.constraint(equalTo: badgeView.trailingAnchor, constant: 8),
            timeLabel.centerYAnchor.constraint(equalTo: badgeView.centerYAnchor),

            titleLabel.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            titleLabel.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            titleLabel.topAnchor.constraint(equalTo: badgeView.bottomAnchor, constant: 4),

            subLabel.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            subLabel.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            subLabel.topAnchor.constraint(equalTo: titleLabel.bottomAnchor, constant: 2),

            previewLabel.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10),
            previewLabel.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            previewLabel.topAnchor.constraint(equalTo: subLabel.bottomAnchor, constant: 2),
        ])
    }

    required init?(coder: NSCoder) { fatalError() }

    func configure(with entry: ActivityEntry) {
        badgeLabel.stringValue = entry.kind.badgeText
        badgeView.layer?.backgroundColor = (entry.isQuiet ? NSColor.systemGray : entry.kind.badgeColor).cgColor
        timeLabel.stringValue = entry.displayTime
        titleLabel.stringValue = entry.title
        titleLabel.textColor = entry.isQuiet ? .secondaryLabelColor : .labelColor
        subLabel.stringValue = entry.subtitle
        previewLabel.stringValue = entry.preview
    }
}

final class ActivityLogWindowController: NSWindowController, NSTableViewDataSource, NSTableViewDelegate, NSSearchFieldDelegate, NSWindowDelegate {
    private let workspaceDir: URL
    private let logsDir: URL

    private let modeControl = NSSegmentedControl(labels: ["行为时间线", "原始运行日志"], trackingMode: .selectOne, target: nil, action: nil)
    private let filterControl = NSSegmentedControl(labels: ["全部", "唤醒", "对话", "推送", "反馈"], trackingMode: .selectOne, target: nil, action: nil)
    private let hideQuietCheck = NSButton(checkboxWithTitle: "隐藏空心跳", target: nil, action: nil)
    private let logFilePopup = NSPopUpButton()
    private let searchField = NSSearchField()
    private let footerLabel = NSTextField(labelWithString: "")

    private let timelineContainer = NSView()
    private let rawLogContainer = NSView()

    // Token Usage Summary Bar (Today / 7d / Total)
    private let todayTokenValueLabel = NSTextField(labelWithString: "0")
    private let todayTokenDetailLabel = NSTextField(labelWithString: "新增 0 · 缓存 0 · 输出 0 · 0 次")
    private let weekTokenValueLabel = NSTextField(labelWithString: "0")
    private let weekTokenDetailLabel = NSTextField(labelWithString: "新增 0 · 缓存 0 · 输出 0 · 0 次")
    private let totalTokenValueLabel = NSTextField(labelWithString: "0")
    private let totalTokenDetailLabel = NSTextField(labelWithString: "新增 0 · 缓存 0 · 输出 0 · 0 次")

    private let tableView = NSTableView()
    private let detailTextView = NSTextView()
    private let rawLogTextView = NSTextView()

    private var allEntries: [ActivityEntry] = []
    private var filteredEntries: [ActivityEntry] = []
    private var tokenSummary = TokenUsageSummary()
    private var selectedEntryId: String?
    private var lastSignature: String = ""
    private var rawLogTextCache: String = ""
    private var refreshTimer: Timer?
    private let availableLogFiles = ["daemon.log", "app.log", "relay.log"]

    init(workspaceDir: URL, logsDir: URL) {
        self.workspaceDir = workspaceDir
        self.logsDir = logsDir

        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 960, height: 640),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.minSize = NSSize(width: 740, height: 480)
        win.title = "Better Me · 后台日志与行为追踪"
        win.isReleasedWhenClosed = false
        win.center()
        super.init(window: win)
        win.delegate = self
        buildUI(in: win)
    }

    required init?(coder: NSCoder) { fatalError() }

    func present() {
        showWindow(nil)
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        reloadData(force: true)
        startAutoRefresh()
    }

    func windowWillClose(_ notification: Notification) {
        refreshTimer?.invalidate()
        refreshTimer = nil
    }

    private func startAutoRefresh() {
        refreshTimer?.invalidate()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            guard let self, self.window?.isVisible == true else { return }
            self.reloadData(force: false)
        }
    }

    private func buildUI(in win: NSWindow) {
        let root = NSView(frame: win.contentView?.bounds ?? NSRect(x: 0, y: 0, width: 960, height: 640))
        root.autoresizingMask = [.width, .height]
        win.contentView = root

        // Top Bar
        let topBar = NSView()
        topBar.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(topBar)

        modeControl.selectedSegment = 0
        modeControl.target = self
        modeControl.action = #selector(onModeChanged)
        modeControl.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(modeControl)

        filterControl.selectedSegment = 0
        filterControl.target = self
        filterControl.action = #selector(onFilterChanged)
        filterControl.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(filterControl)

        hideQuietCheck.state = .off
        hideQuietCheck.controlSize = .small
        hideQuietCheck.font = NSFont.systemFont(ofSize: 11.5)
        hideQuietCheck.target = self
        hideQuietCheck.action = #selector(onFilterChanged)
        hideQuietCheck.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(hideQuietCheck)

        logFilePopup.removeAllItems()
        logFilePopup.addItems(withTitles: availableLogFiles)
        logFilePopup.target = self
        logFilePopup.action = #selector(onLogFileChanged)
        logFilePopup.isHidden = true
        logFilePopup.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(logFilePopup)

        searchField.placeholderString = "筛选工具、文件、关键词…"
        searchField.delegate = self
        searchField.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(searchField)

        let refreshBtn = NSButton(title: "刷新", target: self, action: #selector(onRefreshClicked))
        refreshBtn.bezelStyle = .rounded
        refreshBtn.controlSize = .small
        refreshBtn.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(refreshBtn)

        let openLogsBtn = NSButton(title: "打开日志目录", target: self, action: #selector(onOpenLogsDirClicked))
        openLogsBtn.bezelStyle = .rounded
        openLogsBtn.controlSize = .small
        openLogsBtn.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(openLogsBtn)

        let openWsBtn = NSButton(title: "打开工作区", target: self, action: #selector(onOpenWorkspaceClicked))
        openWsBtn.bezelStyle = .rounded
        openWsBtn.controlSize = .small
        openWsBtn.translatesAutoresizingMaskIntoConstraints = false
        topBar.addSubview(openWsBtn)

        let topSep = NSBox()
        topSep.boxType = .separator
        topSep.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(topSep)

        // Token Summary Strip (Today / 7 Days / Cumulative Total)
        let statsStack = NSStackView()
        statsStack.orientation = .horizontal
        statsStack.distribution = .fillEqually
        statsStack.spacing = 10
        statsStack.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(statsStack)

        func makeStatCard(title: String, valueLabel: NSTextField, detailLabel: NSTextField) -> NSView {
            let box = NSView()
            box.wantsLayer = true
            box.layer?.cornerRadius = 8
            box.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
            box.layer?.borderWidth = 0.5
            box.layer?.borderColor = NSColor.separatorColor.cgColor
            box.translatesAutoresizingMaskIntoConstraints = false

            let titleLbl = NSTextField(labelWithString: title)
            titleLbl.font = NSFont.systemFont(ofSize: 11, weight: .medium)
            titleLbl.textColor = .secondaryLabelColor
            titleLbl.translatesAutoresizingMaskIntoConstraints = false

            valueLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 16, weight: .semibold)
            valueLabel.textColor = .labelColor
            valueLabel.translatesAutoresizingMaskIntoConstraints = false

            detailLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 10.5, weight: .regular)
            detailLabel.textColor = .secondaryLabelColor
            detailLabel.lineBreakMode = .byTruncatingTail
            detailLabel.translatesAutoresizingMaskIntoConstraints = false

            box.addSubview(titleLbl)
            box.addSubview(valueLabel)
            box.addSubview(detailLabel)

            NSLayoutConstraint.activate([
                titleLbl.topAnchor.constraint(equalTo: box.topAnchor, constant: 6),
                titleLbl.leadingAnchor.constraint(equalTo: box.leadingAnchor, constant: 10),
                valueLabel.centerYAnchor.constraint(equalTo: titleLbl.centerYAnchor),
                valueLabel.trailingAnchor.constraint(equalTo: box.trailingAnchor, constant: -10),
                detailLabel.leadingAnchor.constraint(equalTo: box.leadingAnchor, constant: 10),
                detailLabel.trailingAnchor.constraint(equalTo: box.trailingAnchor, constant: -10),
                detailLabel.bottomAnchor.constraint(equalTo: box.bottomAnchor, constant: -6),
            ])
            return box
        }

        statsStack.addArrangedSubview(makeStatCard(title: "今日 Token 消耗", valueLabel: todayTokenValueLabel, detailLabel: todayTokenDetailLabel))
        statsStack.addArrangedSubview(makeStatCard(title: "近 7 天 Token 消耗", valueLabel: weekTokenValueLabel, detailLabel: weekTokenDetailLabel))
        statsStack.addArrangedSubview(makeStatCard(title: "累计 Token 消耗", valueLabel: totalTokenValueLabel, detailLabel: totalTokenDetailLabel))

        let statsSep = NSBox()
        statsSep.boxType = .separator
        statsSep.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(statsSep)

        // Content Containers
        timelineContainer.translatesAutoresizingMaskIntoConstraints = false
        rawLogContainer.translatesAutoresizingMaskIntoConstraints = false
        rawLogContainer.isHidden = true
        root.addSubview(timelineContainer)
        root.addSubview(rawLogContainer)

        buildTimelineView()
        buildRawLogView()

        // Footer Bar
        let botSep = NSBox()
        botSep.boxType = .separator
        botSep.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(botSep)

        footerLabel.font = NSFont.systemFont(ofSize: 11.5)
        footerLabel.textColor = .secondaryLabelColor
        footerLabel.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(footerLabel)

        NSLayoutConstraint.activate([
            topBar.topAnchor.constraint(equalTo: root.topAnchor, constant: 10),
            topBar.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            topBar.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -14),
            topBar.heightAnchor.constraint(equalToConstant: 62),

            modeControl.topAnchor.constraint(equalTo: topBar.topAnchor),
            modeControl.leadingAnchor.constraint(equalTo: topBar.leadingAnchor),

            openWsBtn.centerYAnchor.constraint(equalTo: modeControl.centerYAnchor),
            openWsBtn.trailingAnchor.constraint(equalTo: topBar.trailingAnchor),

            openLogsBtn.centerYAnchor.constraint(equalTo: modeControl.centerYAnchor),
            openLogsBtn.trailingAnchor.constraint(equalTo: openWsBtn.leadingAnchor, constant: -8),

            refreshBtn.centerYAnchor.constraint(equalTo: modeControl.centerYAnchor),
            refreshBtn.trailingAnchor.constraint(equalTo: openLogsBtn.leadingAnchor, constant: -8),

            filterControl.bottomAnchor.constraint(equalTo: topBar.bottomAnchor),
            filterControl.leadingAnchor.constraint(equalTo: topBar.leadingAnchor),

            hideQuietCheck.centerYAnchor.constraint(equalTo: filterControl.centerYAnchor),
            hideQuietCheck.leadingAnchor.constraint(equalTo: filterControl.trailingAnchor, constant: 12),

            logFilePopup.bottomAnchor.constraint(equalTo: topBar.bottomAnchor),
            logFilePopup.leadingAnchor.constraint(equalTo: topBar.leadingAnchor),
            logFilePopup.widthAnchor.constraint(equalToConstant: 150),

            searchField.centerYAnchor.constraint(equalTo: filterControl.centerYAnchor),
            searchField.trailingAnchor.constraint(equalTo: topBar.trailingAnchor),
            searchField.widthAnchor.constraint(equalToConstant: 240),

            topSep.topAnchor.constraint(equalTo: topBar.bottomAnchor, constant: 10),
            topSep.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            topSep.trailingAnchor.constraint(equalTo: root.trailingAnchor),

            statsStack.topAnchor.constraint(equalTo: topSep.bottomAnchor, constant: 8),
            statsStack.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            statsStack.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -14),
            statsStack.heightAnchor.constraint(equalToConstant: 46),

            statsSep.topAnchor.constraint(equalTo: statsStack.bottomAnchor, constant: 8),
            statsSep.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            statsSep.trailingAnchor.constraint(equalTo: root.trailingAnchor),

            timelineContainer.topAnchor.constraint(equalTo: statsSep.bottomAnchor),
            timelineContainer.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            timelineContainer.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            timelineContainer.bottomAnchor.constraint(equalTo: botSep.topAnchor),

            rawLogContainer.topAnchor.constraint(equalTo: statsSep.bottomAnchor),
            rawLogContainer.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            rawLogContainer.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            rawLogContainer.bottomAnchor.constraint(equalTo: botSep.topAnchor),

            botSep.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            botSep.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            botSep.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -28),

            footerLabel.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            footerLabel.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -14),
            footerLabel.centerYAnchor.constraint(equalTo: root.bottomAnchor, constant: -14),
        ])
    }

    private func buildTimelineView() {
        let split = NSSplitView()
        split.isVertical = true
        split.dividerStyle = .thin
        split.translatesAutoresizingMaskIntoConstraints = false
        timelineContainer.addSubview(split)

        // Left: Activity List
        let leftScroll = NSScrollView()
        leftScroll.hasVerticalScroller = true
        leftScroll.borderType = .noBorder
        leftScroll.translatesAutoresizingMaskIntoConstraints = false

        let col = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("activity"))
        col.resizingMask = .autoresizingMask
        tableView.addTableColumn(col)
        tableView.headerView = nil
        tableView.rowHeight = 82
        tableView.usesAlternatingRowBackgroundColors = true
        tableView.columnAutoresizingStyle = .uniformColumnAutoresizingStyle
        tableView.dataSource = self
        tableView.delegate = self
        leftScroll.documentView = tableView

        // Right: Detail Inspector
        let rightScroll = NSScrollView()
        rightScroll.hasVerticalScroller = true
        rightScroll.borderType = .noBorder
        rightScroll.translatesAutoresizingMaskIntoConstraints = false

        detailTextView.isEditable = false
        detailTextView.isSelectable = true
        detailTextView.backgroundColor = .textBackgroundColor
        detailTextView.textContainerInset = NSSize(width: 16, height: 14)
        detailTextView.isVerticallyResizable = true
        detailTextView.isHorizontallyResizable = false
        detailTextView.autoresizingMask = [.width]
        detailTextView.textContainer?.widthTracksTextView = true
        rightScroll.documentView = detailTextView

        split.addArrangedSubview(leftScroll)
        split.addArrangedSubview(rightScroll)
        split.setHoldingPriority(.defaultLow, forSubviewAt: 0)
        split.setHoldingPriority(.defaultLow, forSubviewAt: 1)

        NSLayoutConstraint.activate([
            split.topAnchor.constraint(equalTo: timelineContainer.topAnchor),
            split.bottomAnchor.constraint(equalTo: timelineContainer.bottomAnchor),
            split.leadingAnchor.constraint(equalTo: timelineContainer.leadingAnchor),
            split.trailingAnchor.constraint(equalTo: timelineContainer.trailingAnchor),
            leftScroll.widthAnchor.constraint(greaterThanOrEqualToConstant: 290),
            rightScroll.widthAnchor.constraint(greaterThanOrEqualToConstant: 360),
        ])

        DispatchQueue.main.async {
            split.setPosition(360, ofDividerAt: 0)
        }
    }

    private func buildRawLogView() {
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = true
        scroll.borderType = .noBorder
        scroll.translatesAutoresizingMaskIntoConstraints = false

        rawLogTextView.isEditable = false
        rawLogTextView.isSelectable = true
        rawLogTextView.backgroundColor = .textBackgroundColor
        rawLogTextView.textContainerInset = NSSize(width: 12, height: 10)
        rawLogTextView.font = NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular)
        rawLogTextView.textColor = .labelColor
        rawLogTextView.isVerticallyResizable = true
        rawLogTextView.isHorizontallyResizable = true
        rawLogTextView.autoresizingMask = [.width]
        rawLogTextView.textContainer?.widthTracksTextView = true
        scroll.documentView = rawLogTextView

        rawLogContainer.addSubview(scroll)
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: rawLogContainer.topAnchor),
            scroll.bottomAnchor.constraint(equalTo: rawLogContainer.bottomAnchor),
            scroll.leadingAnchor.constraint(equalTo: rawLogContainer.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: rawLogContainer.trailingAnchor),
        ])
    }

    private func computeDiskSignature() -> String {
        let fm = FileManager.default
        let telDir = workspaceDir.appendingPathComponent("telemetry", isDirectory: true)
        var urls = [
            telDir.appendingPathComponent("runs.jsonl"),
            telDir.appendingPathComponent("chat_history.jsonl"),
            telDir.appendingPathComponent("deliveries.jsonl"),
            telDir.appendingPathComponent("feedback.jsonl"),
        ]
        for fname in availableLogFiles {
            urls.append(logsDir.appendingPathComponent(fname))
        }
        return urls.map { u -> String in
            guard let attrs = try? fm.attributesOfItem(atPath: u.path) else { return "0:0" }
            let sz = (attrs[.size] as? NSNumber)?.int64Value ?? 0
            let mt = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
            return "\(sz):\(Int(mt))"
        }.joined(separator: "|")
    }

    private func reloadData(force: Bool) {
        let sig = computeDiskSignature()
        if !force && sig == lastSignature { return }
        lastSignature = sig

        let ws = workspaceDir
        let logName = availableLogFiles[max(0, min(logFilePopup.indexOfSelectedItem, availableLogFiles.count - 1))]
        let logURL = logsDir.appendingPathComponent(logName)

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let entries = loadActivityEntries(workspaceDir: ws)
            let tokSummary = loadTokenUsageSummary(workspaceDir: ws)
            let rawTxt = readTailText(at: logURL)
            DispatchQueue.main.async {
                guard let self else { return }
                self.allEntries = entries
                self.tokenSummary = tokSummary
                self.rawLogTextCache = rawTxt
                self.renderTokenSummary()
                self.applyFiltersAndRender(preserveSelection: true)
                self.renderRawLog()
            }
        }
    }

    private func renderTokenSummary() {
        func fmtDetail(_ b: TokenUsageBucket) -> String {
            return "新增 \(formatTokenCount(b.input)) · 缓存 \(formatTokenCount(b.cachedInput)) · 输出 \(formatTokenCount(b.output)) · \(b.calls) 次"
        }
        todayTokenValueLabel.stringValue = formatTokenCount(tokenSummary.today.total)
        todayTokenDetailLabel.stringValue = fmtDetail(tokenSummary.today)
        weekTokenValueLabel.stringValue = formatTokenCount(tokenSummary.last7d.total)
        weekTokenDetailLabel.stringValue = fmtDetail(tokenSummary.last7d)
        totalTokenValueLabel.stringValue = formatTokenCount(tokenSummary.total.total)
        totalTokenDetailLabel.stringValue = fmtDetail(tokenSummary.total)
    }

    private func applyFiltersAndRender(preserveSelection: Bool) {
        let kindFilter: ActivityKind?
        switch filterControl.selectedSegment {
        case 1: kindFilter = .wake
        case 2: kindFilter = .chat
        case 3: kindFilter = .delivery
        case 4: kindFilter = .feedback
        default: kindFilter = nil
        }
        let hideQuiet = (hideQuietCheck.state == .on)
        let q = searchField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

        filteredEntries = allEntries.filter { e in
            if let kf = kindFilter, e.kind != kf { return false }
            if hideQuiet && e.isQuiet { return false }
            if !q.isEmpty && !e.searchBlob.contains(q) { return false }
            return true
        }

        tableView.reloadData()

        var targetRow = -1
        if preserveSelection, let sid = selectedEntryId,
           let idx = filteredEntries.firstIndex(where: { $0.id == sid }) {
            targetRow = idx
        } else if !filteredEntries.isEmpty {
            targetRow = 0
        }

        if targetRow >= 0 {
            tableView.selectRowIndexes(IndexSet(integer: targetRow), byExtendingSelection: false)
            selectedEntryId = filteredEntries[targetRow].id
            renderDetail(for: filteredEntries[targetRow])
        } else {
            selectedEntryId = nil
            renderEmptyDetail()
        }
        updateFooter()
    }

    private func renderRawLog() {
        let q = searchField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let textToShow: String
        if rawLogTextCache.isEmpty {
            textToShow = "（当前日志文件为空或尚未生成）"
        } else if q.isEmpty {
            textToShow = rawLogTextCache
        } else {
            let matched = rawLogTextCache.components(separatedBy: .newlines).filter { $0.lowercased().contains(q) }
            textToShow = matched.isEmpty ? "（未找到包含「\(q)」的日志行）" : matched.joined(separator: "\n")
        }
        rawLogTextView.string = textToShow
        if q.isEmpty {
            rawLogTextView.scrollToEndOfDocument(nil)
        }
    }

    private func updateFooter() {
        let nowStr = DateFormatter.localizedString(from: Date(), dateStyle: .none, timeStyle: .medium)
        if modeControl.selectedSegment == 0 {
            let fTot = filteredEntries.reduce(0) { $0 + $1.tokenTotal }
            let fIn = filteredEntries.reduce(0) { $0 + $1.tokenInput }
            let fCached = filteredEntries.reduce(0) { $0 + $1.tokenCached }
            let fOut = filteredEntries.reduce(0) { $0 + $1.tokenOutput }
            let tokNote = fTot > 0
                ? " · 当前筛选 Token \(formatTokenCount(fTot))（新增 \(formatTokenCount(fIn)) / 缓存 \(formatTokenCount(fCached)) / 输出 \(formatTokenCount(fOut))）"
                : ""
            footerLabel.stringValue = "共 \(allEntries.count) 条近期行为，显示 \(filteredEntries.count) 条\(tokNote) · 每 3 秒刷新（\(nowStr)）"
        } else {
            let logName = availableLogFiles[max(0, min(logFilePopup.indexOfSelectedItem, availableLogFiles.count - 1))]
            footerLabel.stringValue = "当前查看：.state/logs/\(logName) · 每 3 秒自动刷新（最近更新 \(nowStr)）"
        }
    }

    private func renderEmptyDetail() {
        let attr = NSAttributedString(
            string: "暂无符合条件的行为记录。\n\n当 Better Me 在后台同步、唤醒思考、实时对话或推送提醒后，每一次行为都会自动出现在这里。",
            attributes: [
                .font: NSFont.systemFont(ofSize: 13),
                .foregroundColor: NSColor.secondaryLabelColor,
            ]
        )
        detailTextView.textStorage?.setAttributedString(attr)
    }

    private func renderDetail(for entry: ActivityEntry) {
        let out = NSMutableAttributedString()

        let h1Attr: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 16, weight: .semibold),
            .foregroundColor: NSColor.labelColor,
        ]
        let secAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12.5, weight: .semibold),
            .foregroundColor: NSColor.labelColor,
        ]
        let keyAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12, weight: .medium),
            .foregroundColor: NSColor.secondaryLabelColor,
        ]
        let valAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 12, weight: .regular),
            .foregroundColor: NSColor.labelColor,
        ]
        let monoAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular),
            .foregroundColor: NSColor.labelColor,
        ]
        let monoOkAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .medium),
            .foregroundColor: NSColor.systemGreen,
        ]
        let monoErrAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .medium),
            .foregroundColor: NSColor.systemRed,
        ]
        let bodyAttr: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 13, weight: .regular),
            .foregroundColor: NSColor.labelColor,
        ]

        out.append(NSAttributedString(string: "[\(entry.kind.badgeText)] \(entry.title)\n\n", attributes: h1Attr))

        for (k, v) in entry.detailSections {
            out.append(NSAttributedString(string: "\(k)：", attributes: keyAttr))
            out.append(NSAttributedString(string: "\(v)\n", attributes: valAttr))
        }

        if !entry.filesModified.isEmpty {
            out.append(NSAttributedString(string: "\n修改的文件（\(entry.filesModified.count)）\n", attributes: secAttr))
            for p in entry.filesModified {
                out.append(NSAttributedString(string: "  • \(p)\n", attributes: monoAttr))
            }
        }

        if !entry.outboxActions.isEmpty {
            out.append(NSAttributedString(string: "\nOutbox 提醒动作（\(entry.outboxActions.count)）\n", attributes: secAttr))
            for act in entry.outboxActions {
                out.append(NSAttributedString(string: "  • \(act)\n", attributes: monoAttr))
            }
        }

        if !entry.toolSteps.isEmpty {
            out.append(NSAttributedString(string: "\n工具调用轨迹（共 \(entry.toolSteps.count) 次）\n", attributes: secAttr))
            for st in entry.toolSteps {
                let mark = st.ok ? "✓" : "✗"
                let stepPrefix = st.step > 0 ? String(format: "  #%02d ", st.step) : "  • "
                out.append(NSAttributedString(string: stepPrefix, attributes: keyAttr))
                out.append(NSAttributedString(string: "\(mark) ", attributes: st.ok ? monoOkAttr : monoErrAttr))
                out.append(NSAttributedString(string: st.tool, attributes: monoAttr))
                if !st.detail.isEmpty {
                    out.append(NSAttributedString(string: "  \(st.detail)", attributes: keyAttr))
                }
                out.append(NSAttributedString(string: "\n", attributes: monoAttr))
            }
        } else if !entry.fallbackTools.isEmpty {
            out.append(NSAttributedString(string: "\n调用的工具（共 \(entry.fallbackTools.count) 次，历史记录无参数明细）\n", attributes: secAttr))
            var counts: [String: Int] = [:]
            var order: [String] = []
            for t in entry.fallbackTools {
                if counts[t] == nil { order.append(t) }
                counts[t, default: 0] += 1
            }
            let summary = order.map { "\($0) ×\(counts[$0] ?? 1)" }.joined(separator: "  ·  ")
            out.append(NSAttributedString(string: "  \(summary)\n", attributes: monoAttr))
        }

        out.append(NSAttributedString(string: "\n详细内容\n", attributes: secAttr))
        out.append(NSAttributedString(string: entry.bodyText + "\n", attributes: bodyAttr))

        detailTextView.textStorage?.setAttributedString(out)
        detailTextView.scrollToBeginningOfDocument(nil)
    }

    // MARK: NSTableViewDataSource & Delegate

    func numberOfRows(in tableView: NSTableView) -> Int {
        return filteredEntries.count
    }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        let cellId = NSUserInterfaceItemIdentifier("ActivityRowCell")
        let cell = (tableView.makeView(withIdentifier: cellId, owner: self) as? ActivityRowCellView)
            ?? ActivityRowCellView(frame: .zero)
        cell.identifier = cellId
        if row >= 0 && row < filteredEntries.count {
            cell.configure(with: filteredEntries[row])
        }
        return cell
    }

    func tableViewSelectionDidChange(_ notification: Notification) {
        let row = tableView.selectedRow
        if row >= 0 && row < filteredEntries.count {
            selectedEntryId = filteredEntries[row].id
            renderDetail(for: filteredEntries[row])
        }
    }

    // MARK: Actions

    func controlTextDidChange(_ obj: Notification) {
        if modeControl.selectedSegment == 0 {
            applyFiltersAndRender(preserveSelection: true)
        } else {
            renderRawLog()
        }
    }

    @objc private func onModeChanged() {
        let isTimeline = (modeControl.selectedSegment == 0)
        timelineContainer.isHidden = !isTimeline
        rawLogContainer.isHidden = isTimeline
        filterControl.isHidden = !isTimeline
        hideQuietCheck.isHidden = !isTimeline
        logFilePopup.isHidden = isTimeline
        searchField.placeholderString = isTimeline ? "筛选工具、文件、关键词…" : "过滤日志行…"
        if isTimeline {
            applyFiltersAndRender(preserveSelection: true)
        } else {
            reloadData(force: true)
        }
        updateFooter()
    }

    @objc private func onFilterChanged() {
        applyFiltersAndRender(preserveSelection: true)
    }

    @objc private func onLogFileChanged() {
        reloadData(force: true)
    }

    @objc private func onRefreshClicked() {
        reloadData(force: true)
    }

    @objc private func onOpenLogsDirClicked() {
        NSWorkspace.shared.open(logsDir)
    }

    @objc private func onOpenWorkspaceClicked() {
        NSWorkspace.shared.open(workspaceDir)
    }
}

// MARK: - Managed Child Service

final class ManagedService {
    let name: String
    let displayName: String
    let executable: String
    let arguments: [String]
    let workingDirectory: URL
    let environment: [String: String]
    let logURL: URL

    private let queue = DispatchQueue(label: "com.better-me.proc")
    private var process: Process?
    private var logHandle: FileHandle?
    private var shouldRun = false
    private var restartDelay: TimeInterval = 2.0
    private var lastStartTime: Date = .distantPast
    var onStateChange: (() -> Void)?

    init(
        name: String,
        displayName: String,
        executable: String,
        arguments: [String],
        workingDirectory: URL,
        environment: [String: String],
        logURL: URL
    ) {
        self.name = name
        self.displayName = displayName
        self.executable = executable
        self.arguments = arguments
        self.workingDirectory = workingDirectory
        self.environment = environment
        self.logURL = logURL
    }

    private let runningLock = NSLock()
    private var _isRunningCached = false

    private func setRunningCached(_ value: Bool) {
        runningLock.lock()
        _isRunningCached = value
        runningLock.unlock()
    }

    var isRunning: Bool {
        runningLock.lock()
        let v = _isRunningCached
        runningLock.unlock()
        return v
    }

    func start() {
        queue.async { [weak self] in
            guard let self else { return }
            self.shouldRun = true
            self.launchLocked()
        }
    }

    func stopSync() {
        queue.sync {
            self.shouldRun = false
            self.terminateLocked()
        }
    }

    private func launchLocked() {
        if let p = process, p.isRunning { return }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = arguments
        proc.currentDirectoryURL = workingDirectory
        proc.environment = environment

        if let fh = openAppendLogFile(at: logURL) {
            self.logHandle = fh
            proc.standardOutput = fh
            proc.standardError = fh
        }

        proc.terminationHandler = { [weak self] terminated in
            guard let self else { return }
            self.queue.async {
                let isCurrent = (self.process === terminated)
                if isCurrent {
                    self.process = nil
                    self.setRunningCached(false)
                    try? self.logHandle?.close()
                    self.logHandle = nil
                }
                DispatchQueue.main.async { self.onStateChange?() }

                guard isCurrent && self.shouldRun else { return }
                let uptime = Date().timeIntervalSince(self.lastStartTime)
                self.restartDelay = uptime > 30.0 ? 2.0 : min(15.0, self.restartDelay * 2.0)
                let delay = self.restartDelay
                self.queue.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self, self.shouldRun else { return }
                    self.launchLocked()
                }
            }
        }

        do {
            self.lastStartTime = Date()
            try proc.run()
            self.process = proc
            self.setRunningCached(true)
            DispatchQueue.main.async { self.onStateChange?() }
        } catch {
            self.setRunningCached(false)
            try? self.logHandle?.close()
            self.logHandle = nil
            appendAppLog(at: logURL, message: "[BetterMe.app] failed to start \(name): \(error)")
            DispatchQueue.main.async { self.onStateChange?() }
            if self.shouldRun {
                let delay = self.restartDelay
                self.restartDelay = min(15.0, self.restartDelay * 2.0)
                self.queue.asyncAfter(deadline: .now() + delay) { [weak self] in
                    guard let self, self.shouldRun else { return }
                    self.launchLocked()
                }
            }
        }
    }

    private func terminateLocked() {
        guard let p = process else {
            setRunningCached(false)
            return
        }
        if p.isRunning {
            p.terminate()
            let deadline = Date().addingTimeInterval(2.5)
            while p.isRunning && Date() < deadline { usleep(50_000) }
            if p.isRunning { kill(p.processIdentifier, SIGKILL) }
        }
        process = nil
        setRunningCached(false)
        try? logHandle?.close()
        logHandle = nil
    }
}

// MARK: - App Delegate

final class BetterMeAppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var statusItem: NSStatusItem!
    private var menu: NSMenu!

    private var projectRoot: URL!
    private var workspaceDir: URL!
    private var stateDir: URL!
    private var logsDir: URL!
    private var appLogURL: URL!
    private var relayPort: Int = 8780
    private let serviceLifecycleQueue = DispatchQueue(label: "com.better-me.service-lifecycle")
    private var isShuttingDown: Bool = false
    private let servicesLock = NSLock()
    private var services: [ManagedService] = []

    private var toastPresenter: BetterMeToastPresenter!
    private var toastWatcher: ToastQueueWatcher!
    private var settingsController: SettingsWindowController?
    private var activityLogController: ActivityLogWindowController?

    private var activeTaskLabel: String?
    private let oauthLock = NSLock()
    private var activeOAuthProcess: Process?

    // Minimalist menu items
    private let headerItem = NSMenuItem(title: "Better Me · 启动中...", action: nil, keyEquivalent: "")
    private let feishuItem = NSMenuItem(title: "飞书：检测中...", action: nil, keyEquivalent: "")
    private let wechatItem = NSMenuItem(title: "微信：检测中...", action: nil, keyEquivalent: "")
    private let digestItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private let outboxItem = NSMenuItem(title: "待处理提醒：0 条", action: nil, keyEquivalent: "")
    private let tokenItem = NSMenuItem(title: "Token 消耗：今日 0 · 累计 0", action: nil, keyEquivalent: "")
    private var lastDigestSnapshot: DigestProgressSnapshot?

    private var refreshTimer: Timer?
    private var signalSources: [DispatchSourceSignal] = []

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let bundleID = Bundle.main.bundleIdentifier {
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
                .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
            if !others.isEmpty {
                NSApp.terminate(nil)
                return
            }
        }

        resolvePaths()
        ensureWorkspaceInitialized()
        setupMainMenu()

        toastPresenter = BetterMeToastPresenter(workspaceDir: workspaceDir)
        toastWatcher = ToastQueueWatcher(stateDir: stateDir) { [weak self] title, body, path, url in
            self?.toastPresenter.show(title: title, body: body, actionPath: path, actionURL: url)
        }
        toastWatcher.start()

        setupStatusBar()
        setupSignalHandlers()
        buildAndStartServices()
        refreshLocalState()

        refreshTimer = Timer.scheduledTimer(withTimeInterval: 10.0, repeats: true) { [weak self] _ in
            self?.refreshLocalState()
            self?.toastWatcher.drainQueue()
        }

        let onboarding = onboardingStatus()
        if onboarding.needsModel || onboarding.needsFeishu {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) { [weak self] in
                self?.openSettingsWindow(needsModel: onboarding.needsModel, needsFeishu: onboarding.needsFeishu)
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        refreshTimer?.invalidate()
        toastWatcher?.stop()
        cancelActiveOAuthProcess()
        stopAllServices(markShutdown: true)
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu(title: "Better Me")
        appMenu.addItem(withTitle: "后台日志…", action: #selector(onOpenActivityLog), keyEquivalent: "l")
        appMenu.addItem(withTitle: "偏好设置与配置向导…", action: #selector(onOpenSettings), keyEquivalent: ",")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 Better Me", action: #selector(onQuit), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    private func ensureWorkspaceInitialized() {
        let idURL = workspaceDir.appendingPathComponent("identity.md")
        if FileManager.default.fileExists(atPath: idURL.path) { return }
        let runtime = currentPythonAndEnv()
        let root = projectRoot!
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: runtime.pythonExe)
            proc.arguments = ["-m", "better_me.cli", "init"]
            proc.currentDirectoryURL = root
            proc.environment = runtime.env
            do {
                try proc.run()
                proc.waitUntilExit()
            } catch {
                NSLog("Better Me workspace init failed: \(error)")
            }
            DispatchQueue.main.async {
                self?.settingsController?.reloadFromDisk()
            }
        }
    }

    private func onboardingStatus() -> (needsModel: Bool, needsFeishu: Bool) {
        let envURL = projectRoot.appendingPathComponent(".env")
        let dotenv = loadDotEnv(at: envURL)
        let provider = (dotenv["BETTER_ME_PROVIDER"] ?? "openai_compat").lowercased()
        let isLocal = isTruthy(dotenv["BETTER_ME_IS_LOCAL_MODEL"])
        let hasKey = !(dotenv["BETTER_ME_API_KEY"] ?? "").isEmpty
            || !(dotenv["OPENAI_API_KEY"] ?? "").isEmpty
            || !(dotenv["ANTHROPIC_API_KEY"] ?? "").isEmpty
            || !(dotenv["GEMINI_API_KEY"] ?? "").isEmpty
        let needsModel = !FileManager.default.fileExists(atPath: envURL.path)
            || (provider != "mock" && !isLocal && !hasKey)

        let fsTokens = readJSONDict(at: stateDir.appendingPathComponent("feishu_tokens.json")) ?? [:]
        let fsAuth = !((fsTokens["access_token"] as? String) ?? "").isEmpty
            || !((fsTokens["refresh_token"] as? String) ?? "").isEmpty
        return (needsModel, !fsAuth)
    }

    private func openSettingsWindow(needsModel: Bool = false, needsFeishu: Bool = false) {
        if settingsController == nil {
            let ctrl = SettingsWindowController(
                projectRoot: projectRoot,
                workspaceDir: workspaceDir,
                stateDir: stateDir,
                logsDir: logsDir
            )
            ctrl.onSaveAndRestart = { [weak self] in self?.onRestartServices() }
            ctrl.onFeishuAuth = { [weak self] done in self?.runFeishuAuth(completion: done) }
            ctrl.onBootstrapAll = { [weak self] days, done in self?.runBootstrapAll(days: days, completion: done) }
            ctrl.onTestLLM = { [weak self] provider, model, baseURL, apiKey, isLocal, thinking, effort, done in
                self?.runLLMConnectivityTest(
                    provider: provider,
                    model: model,
                    baseURL: baseURL,
                    apiKey: apiKey,
                    isLocal: isLocal,
                    thinking: thinking,
                    reasoningEffort: effort,
                    completion: done
                )
            }
            ctrl.onTestWechat = { [weak self] done in
                self?.runWechatStatusCheck(completion: done)
            }
            ctrl.onSetupWechat = { [weak self] done in
                self?.runWechatOneClickSetup(completion: done)
            }
            ctrl.onToastFeedback = { [weak self] title, body in
                self?.toastPresenter.show(title: title, body: body)
            }
            ctrl.onOpenActivityLog = { [weak self] in
                self?.openActivityLogWindow()
            }
            settingsController = ctrl
        }
        settingsController?.reloadFromDisk()
        if needsModel || needsFeishu {
            settingsController?.selectInitialTab(needsModel: needsModel, needsFeishu: needsFeishu)
        }
        NSApp.activate(ignoringOtherApps: true)
        settingsController?.showWindow(nil)
        settingsController?.window?.makeKeyAndOrderFront(nil)
    }

    private func openActivityLogWindow() {
        if activityLogController == nil {
            activityLogController = ActivityLogWindowController(
                workspaceDir: workspaceDir,
                logsDir: logsDir
            )
        }
        activityLogController?.present()
    }

    private func resolvePaths() {
        let env = ProcessInfo.processInfo.environment
        let plistRoot = Bundle.main.object(forInfoDictionaryKey: "BetterMeProjectRoot") as? String
        let configFileRoot: String? = {
            let cfg = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(".config/better-me/project_root")
            return (try? String(contentsOf: cfg, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines)
        }()

        let chosenRoot = [env["BETTER_ME_PROJECT_ROOT"], plistRoot, configFileRoot]
            .compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first { !$0.isEmpty && FileManager.default.fileExists(atPath: $0) }
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("git-home/better-me").path

        projectRoot = URL(fileURLWithPath: chosenRoot, isDirectory: true)
        let dotenv = loadDotEnv(at: projectRoot.appendingPathComponent(".env"))

        let wsRaw = (dotenv["BETTER_ME_WORKSPACE"] ?? "./workspace").trimmingCharacters(in: .whitespacesAndNewlines)
        if wsRaw.hasPrefix("/") || wsRaw.hasPrefix("~") {
            workspaceDir = URL(fileURLWithPath: (wsRaw as NSString).expandingTildeInPath, isDirectory: true)
        } else {
            workspaceDir = projectRoot.appendingPathComponent(wsRaw, isDirectory: true).standardizedFileURL
        }
        stateDir = workspaceDir.appendingPathComponent(".state", isDirectory: true)
        logsDir = stateDir.appendingPathComponent("logs", isDirectory: true)
        appLogURL = logsDir.appendingPathComponent("app.log")
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
    }

    private func currentPythonAndEnv(extraEnv: [String: String] = [:]) -> (pythonExe: String, uvExe: String?, env: [String: String]) {
        let pythonExe = resolveExecutable([
            projectRoot.appendingPathComponent(".venv/bin/python").path,
            projectRoot.appendingPathComponent(".venv/bin/python3").path,
            "/opt/homebrew/bin/python3",
            "/usr/bin/python3",
        ]) ?? "/usr/bin/python3"

        let uvExe = resolveExecutable([
            "~/.local/bin/uv",
            "/opt/homebrew/bin/uv",
            "/usr/local/bin/uv",
        ])

        var env = ProcessInfo.processInfo.environment
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        var pathParts = [
            URL(fileURLWithPath: pythonExe).deletingLastPathComponent().path,
            "\(home)/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
        if let uv = uvExe {
            pathParts.insert(URL(fileURLWithPath: uv).deletingLastPathComponent().path, at: 0)
        }
        var deduped: [String] = []
        for p in pathParts where !deduped.contains(p) { deduped.append(p) }
        env["PATH"] = deduped.joined(separator: ":")
        env["PYTHONPATH"] = projectRoot.appendingPathComponent("src").path
        env["PYTHONUNBUFFERED"] = "1"
        env["HOME"] = home
        for (k, v) in extraEnv { env[k] = v }
        return (pythonExe, uvExe, env)
    }

    private func shouldHostRelay(dotenv: [String: String]) -> Bool {
        let appId = (dotenv["FEISHU_APP_ID"] ?? "").trimmingCharacters(in: .whitespaces)
        let appSecret = (dotenv["FEISHU_APP_SECRET"] ?? "").trimmingCharacters(in: .whitespaces)
        let relayUrl = (dotenv["FEISHU_RELAY_URL"] ?? "").trimmingCharacters(in: .whitespaces)
        guard !appId.isEmpty, !appSecret.isEmpty, !relayUrl.isEmpty else { return false }
        guard let url = URL(string: relayUrl), let host = url.host?.lowercased() else { return false }
        return localIPv4Addresses().contains(host)
    }

    private func buildAndStartServices() {
        serviceLifecycleQueue.sync {
            self.buildAndStartServicesLocked()
        }
    }

    private func buildAndStartServicesAsync(completion: (() -> Void)? = nil) {
        serviceLifecycleQueue.async { [weak self] in
            guard let self else { return }
            self.buildAndStartServicesLocked()
            if let completion {
                DispatchQueue.main.async { completion() }
            }
        }
    }

    private func buildAndStartServicesLocked() {
        if isShuttingDown { return }
        stopAllServicesLocked()

        let dotenv = loadDotEnv(at: projectRoot.appendingPathComponent(".env"))
        let runtime = currentPythonAndEnv()
        var built: [ManagedService] = []

        if shouldHostRelay(dotenv: dotenv) {
            let effectiveRelayPort = URL(string: (dotenv["FEISHU_RELAY_URL"] ?? "").trimmingCharacters(in: .whitespaces))?.port ?? relayPort
            let exe = runtime.uvExe ?? runtime.pythonExe
            let args: [String] = runtime.uvExe != nil
                ? ["run", "--with", "lark-oapi", "--python", "3.12", "better-me", "relay", "--host", "0.0.0.0", "--port", "\(effectiveRelayPort)"]
                : ["-m", "better_me.cli", "relay", "--host", "0.0.0.0", "--port", "\(effectiveRelayPort)"]
            built.append(ManagedService(
                name: "relay",
                displayName: "Relay",
                executable: exe,
                arguments: args,
                workingDirectory: projectRoot,
                environment: runtime.env,
                logURL: logsDir.appendingPathComponent("relay.log")
            ))
        }

        let directFeishuWS = !(dotenv["FEISHU_APP_ID"] ?? "").isEmpty
            && !(dotenv["FEISHU_APP_SECRET"] ?? "").isEmpty
            && (dotenv["FEISHU_RELAY_URL"] ?? "").isEmpty
        let daemonExe = (directFeishuWS && runtime.uvExe != nil) ? runtime.uvExe! : runtime.pythonExe
        let daemonArgs: [String] = (directFeishuWS && runtime.uvExe != nil)
            ? ["run", "--with", "lark-oapi", "--python", "3.12", "better-me", "daemon", "--wake-every-min", "60", "--poll-sec", "3", "--macos-notify"]
            : ["-m", "better_me.cli", "daemon", "--wake-every-min", "60", "--poll-sec", "3", "--macos-notify"]

        built.append(ManagedService(
            name: "daemon",
            displayName: "Daemon",
            executable: daemonExe,
            arguments: daemonArgs,
            workingDirectory: projectRoot,
            environment: runtime.env,
            logURL: logsDir.appendingPathComponent("daemon.log")
        ))

        servicesLock.lock()
        services = built
        servicesLock.unlock()
        for svc in built {
            svc.onStateChange = { [weak self] in self?.updateServiceStatusUI() }
            svc.start()
        }
        updateServiceStatusUI()
    }

    private func stopAllServices(markShutdown: Bool = false) {
        serviceLifecycleQueue.sync {
            if markShutdown { self.isShuttingDown = true }
            self.stopAllServicesLocked()
        }
    }

    private func stopAllServicesLocked() {
        servicesLock.lock()
        let snapshot = services
        services = []
        servicesLock.unlock()
        for svc in snapshot.reversed() { svc.stopSync() }
    }

    private func cancelActiveOAuthProcess() {
        oauthLock.lock()
        let proc = activeOAuthProcess
        activeOAuthProcess = nil
        oauthLock.unlock()
        if let proc, proc.isRunning { proc.terminate() }
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            if let img = NSImage(systemSymbolName: "brain.head.profile", accessibilityDescription: "Better Me") {
                img.isTemplate = true
                btn.image = img
            } else {
                btn.title = "BM"
            }
            btn.toolTip = "Better Me"
        }

        menu = NSMenu()
        menu.delegate = self

        headerItem.isEnabled = false
        feishuItem.isEnabled = false
        wechatItem.isEnabled = false
        digestItem.isEnabled = false
        digestItem.isHidden = true
        outboxItem.isEnabled = false
        tokenItem.isEnabled = false

        menu.addItem(headerItem)
        menu.addItem(feishuItem)
        menu.addItem(wechatItem)
        menu.addItem(digestItem)
        menu.addItem(outboxItem)
        menu.addItem(tokenItem)
        menu.addItem(NSMenuItem.separator())

        let openFeishu = NSMenuItem(title: "打开飞书对话", action: #selector(onOpenFeishu), keyEquivalent: "o")
        openFeishu.target = self
        menu.addItem(openFeishu)

        let syncNow = NSMenuItem(title: "立即同步消息", action: #selector(onSyncNow), keyEquivalent: "s")
        syncNow.target = self
        menu.addItem(syncNow)

        let activityLogItem = NSMenuItem(title: "后台日志…", action: #selector(onOpenActivityLog), keyEquivalent: "l")
        activityLogItem.target = self
        menu.addItem(activityLogItem)

        menu.addItem(NSMenuItem.separator())

        let settingsItem = NSMenuItem(title: "偏好设置与配置向导…", action: #selector(onOpenSettings), keyEquivalent: ",")
        settingsItem.target = self
        menu.addItem(settingsItem)

        let updateItem = NSMenuItem(title: "检查并更新代码", action: #selector(onCheckAndUpdate), keyEquivalent: "u")
        updateItem.target = self
        menu.addItem(updateItem)

        let restartItem = NSMenuItem(title: "重启后台服务", action: #selector(onRestartServices), keyEquivalent: "r")
        restartItem.target = self
        menu.addItem(restartItem)

        let quitItem = NSMenuItem(title: "退出 Better Me", action: #selector(onQuit), keyEquivalent: "q")
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem.menu = menu
    }

    private func setupSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        signal(SIGUSR1, SIG_IGN)

        let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        termSrc.setEventHandler { [weak self] in
            self?.toastWatcher?.stop()
            self?.cancelActiveOAuthProcess()
            self?.stopAllServices()
            NSApp.terminate(nil)
        }
        termSrc.resume()

        let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        intSrc.setEventHandler { [weak self] in
            self?.toastWatcher?.stop()
            self?.cancelActiveOAuthProcess()
            self?.stopAllServices()
            NSApp.terminate(nil)
        }
        intSrc.resume()

        let usr1Src = DispatchSource.makeSignalSource(signal: SIGUSR1, queue: serviceLifecycleQueue)
        usr1Src.setEventHandler { [weak self] in
            guard let self else { return }
            self.buildAndStartServicesLocked()
            DispatchQueue.main.async {
                self.refreshLocalState()
            }
        }
        usr1Src.resume()

        signalSources = [termSrc, intSrc, usr1Src]
    }

    func menuWillOpen(_ menu: NSMenu) {
        updateServiceStatusUI()
        refreshLocalState()
    }

    private func updateServiceStatusUI() {
        if !Thread.isMainThread {
            DispatchQueue.main.async { [weak self] in self?.updateServiceStatusUI() }
            return
        }
        if let busy = activeTaskLabel {
            headerItem.title = "↻ Better Me · \(busy)..."
            return
        }
        servicesLock.lock()
        let snapshot = services
        servicesLock.unlock()
        let runningCount = snapshot.filter { $0.isRunning }.count
        let total = snapshot.count
        if total > 0 && runningCount == total {
            if let snap = lastDigestSnapshot {
                if snap.paused && (snap.totalInbox > 0 || !snap.pausedReason.isEmpty) {
                    headerItem.title = "⚠ Better Me · 后台消化暂停"
                } else if snap.totalInbox > 0 {
                    headerItem.title = "↻ Better Me · 后台消化中（剩 \(snap.totalInbox) 批）"
                } else {
                    headerItem.title = "● Better Me · 运行中"
                }
            } else {
                headerItem.title = "● Better Me · 运行中"
            }
        } else if runningCount > 0 {
            headerItem.title = "◐ Better Me · 启动中..."
        } else {
            headerItem.title = "○ Better Me · 未运行"
        }
    }

    private func refreshLocalState() {
        let ws = workspaceDir!
        let stDir = stateDir!
        let envURL = projectRoot.appendingPathComponent(".env")

        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self else { return }
            let fm = FileManager.default
            let dotenv = loadDotEnv(at: envURL)

            // 1. Feishu status
            let fsTokens = readJSONDict(at: stDir.appendingPathComponent("feishu_tokens.json")) ?? [:]
            let fsSync = readJSONDict(at: stDir.appendingPathComponent("feishu_sync_state.json")) ?? [:]
            let fsAuthorized = !((fsTokens["access_token"] as? String) ?? "").isEmpty
                || !((fsTokens["refresh_token"] as? String) ?? "").isEmpty
            let fsUser = ((fsTokens["user_name"] as? String) ?? (fsTokens["open_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            let minGranted = ((fsTokens["scope"] as? String) ?? "").contains("minutes:minutes.transcript:export")
            let fsTime = shortTimeString(fsSync["last_sync_at"] as? String)
            let feishuTitle: String
            if fsAuthorized {
                let minTag = minGranted ? " + 妙记" : ""
                let syncTag = fsTime.isEmpty ? "" : " · \(fsTime)"
                feishuTitle = "飞书：已连接 · \(fsUser.isEmpty ? "已绑定" : fsUser)\(minTag)\(syncTag)"
            } else {
                feishuTitle = "飞书：待授权（请在偏好设置中绑定）"
            }

            // 2. WeChat status
            let wxEnabled = isTruthy(dotenv["BETTER_ME_WECHAT_ENABLED"])
            let wxSync = readJSONDict(at: stDir.appendingPathComponent("wechat_sync_state.json")) ?? [:]
            let wxLast = shortTimeString(wxSync["last_sync_at"] as? String)
            let wxSelf = (wxSync["self_wxid"] as? String) ?? ""
            let wxSessions = (wxSync["session_cursors"] as? [String: Any]) ?? [:]
            let wechatTitle: String
            if !wxEnabled {
                wechatTitle = "微信：未启用"
            } else if !wxLast.isEmpty || !wxSelf.isEmpty || !wxSessions.isEmpty {
                let syncTag = wxLast.isEmpty ? "" : " · \(wxLast)"
                wechatTitle = "微信：已就绪（只读）\(syncTag)"
            } else {
                wechatTitle = "微信：待权限确认"
            }

            // 3. Pending/Delivered outbox count
            let outboxURL = ws.appendingPathComponent("outbox", isDirectory: true)
            let outboxEntries = (try? fm.contentsOfDirectory(at: outboxURL, includingPropertiesForKeys: nil)) ?? []
            var activeOutbox = 0
            for fileURL in outboxEntries where fileURL.pathExtension == "json" {
                if let obj = readJSONDict(at: fileURL),
                   let status = obj["status"] as? String,
                   status == "pending" || status == "delivered" {
                    activeOutbox += 1
                }
            }
            let outboxTitle = "待处理提醒：\(activeOutbox) 条"

            // 4. Token usage summary (Today & Cumulative Total)
            let tokSummary = loadTokenUsageSummary(workspaceDir: ws)
            let tokenTitle = "Token 消耗：今日 \(formatTokenCount(tokSummary.today.total)) · 累计 \(formatTokenCount(tokSummary.total.total))"

            // 5. Live background digestion / bootstrap queue progress
            let digestSnap = loadDigestProgressSnapshot(workspaceDir: ws, stateDir: stDir)

            DispatchQueue.main.async {
                self.feishuItem.title = feishuTitle
                self.wechatItem.title = wechatTitle
                self.lastDigestSnapshot = digestSnap
                if let digestTitle = digestSnap.menuTitle {
                    self.digestItem.title = digestTitle
                    self.digestItem.isHidden = false
                } else {
                    self.digestItem.title = ""
                    self.digestItem.isHidden = true
                }
                self.outboxItem.title = outboxTitle
                self.tokenItem.title = tokenTitle
                self.updateServiceStatusUI()
                self.settingsController?.refreshLiveStatusOnly()
            }
        }
    }

    private func runCLISequence(
        commands: [[String]],
        label: String,
        extraEnv: [String: String] = [:],
        trackAsOAuth: Bool = false,
        completion: ((Bool, String) -> Void)? = nil
    ) {
        DispatchQueue.main.async {
            self.activeTaskLabel = label
            self.updateServiceStatusUI()
        }

        let runtime = currentPythonAndEnv(extraEnv: extraEnv)
        let root = projectRoot!
        let logFile = appLogURL!

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            var allOK = true
            var lastOutput = ""

            for args in commands {
                let proc = Process()
                proc.executableURL = URL(fileURLWithPath: runtime.pythonExe)
                proc.arguments = args
                proc.currentDirectoryURL = root
                proc.environment = runtime.env

                let pipe = Pipe()
                proc.standardOutput = pipe
                proc.standardError = pipe

                if trackAsOAuth {
                    self.oauthLock.lock()
                    self.activeOAuthProcess = proc
                    self.oauthLock.unlock()
                }

                appendAppLog(at: logFile, message: "[action:\(label)] run: \(args.joined(separator: " "))")
                do {
                    try proc.run()
                    let data = pipe.fileHandleForReading.readDataToEndOfFile()
                    proc.waitUntilExit()
                    let text = (String(data: data, encoding: .utf8) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !text.isEmpty { lastOutput = text }
                    if proc.terminationStatus != 0 {
                        allOK = false
                        appendAppLog(at: logFile, message: "[action:\(label)] failed (exit \(proc.terminationStatus)): \(text.suffix(400))")
                        break
                    } else {
                        appendAppLog(at: logFile, message: "[action:\(label)] ok")
                    }
                } catch {
                    allOK = false
                    lastOutput = error.localizedDescription
                    appendAppLog(at: logFile, message: "[action:\(label)] error: \(error)")
                    break
                }

                if trackAsOAuth {
                    self.oauthLock.lock()
                    if self.activeOAuthProcess === proc { self.activeOAuthProcess = nil }
                    self.oauthLock.unlock()
                }
            }

            DispatchQueue.main.async {
                if self.activeTaskLabel == label { self.activeTaskLabel = nil }
                self.updateServiceStatusUI()
                self.refreshLocalState()
                completion?(allOK, lastOutput)
            }
        }
    }

    private func runLLMConnectivityTest(
        provider: String,
        model: String,
        baseURL: String,
        apiKey: String,
        isLocal: Bool,
        thinking: Bool,
        reasoningEffort: String,
        completion: @escaping (Bool, String) -> Void
    ) {
        var args = ["-m", "better_me.cli", "--provider", provider]
        if !model.isEmpty { args.append(contentsOf: ["--model", model]) }
        args.append(contentsOf: ["llm", "test"])
        if !baseURL.isEmpty { args.append(contentsOf: ["--base-url", baseURL]) }
        args.append(contentsOf: ["--thinking", thinking ? "enabled" : "disabled"])
        if !reasoningEffort.isEmpty { args.append(contentsOf: ["--reasoning-effort", reasoningEffort]) }
        if isLocal { args.append("--local") }

        var extraEnv: [String: String] = [:]
        if !apiKey.isEmpty { extraEnv["BETTER_ME_API_KEY"] = apiKey }

        let runtime = currentPythonAndEnv(extraEnv: extraEnv)
        let root = projectRoot!
        DispatchQueue.global(qos: .userInitiated).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: runtime.pythonExe)
            proc.arguments = args
            proc.currentDirectoryURL = root
            proc.environment = runtime.env
            let pipe = Pipe()
            proc.standardOutput = pipe
            proc.standardError = pipe
            do {
                try proc.run()
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                proc.waitUntilExit()
                let text = String(data: data, encoding: .utf8) ?? ""
                if let obj = parseJSONFromOutput(text) {
                    let ok = (obj["ok"] as? Bool) ?? false
                    let ms = (obj["elapsed_ms"] as? Int) ?? 0
                    if ok {
                        let sec = String(format: "%.1fs", Double(ms) / 1000.0)
                        completion(true, "● 连通成功 (\(sec))")
                    } else {
                        let err = (obj["error"] as? String) ?? "连接失败"
                        completion(false, "✗ \(String(err.prefix(90)))")
                    }
                } else {
                    let tail = text.components(separatedBy: .newlines).last ?? "连接失败"
                    completion(false, "✗ \(String(tail.prefix(90)))")
                }
            } catch {
                completion(false, "✗ \(error.localizedDescription)")
            }
        }
    }

    private func runWechatStatusCheck(completion: @escaping (Bool, String) -> Void) {
        if !hasFullDiskAccess() {
            completion(false, "○ 请先点「完全磁盘访问权限…」勾选 Better Me 并重启")
            return
        }
        let runtime = currentPythonAndEnv()
        let root = projectRoot!
        DispatchQueue.global(qos: .userInitiated).async {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: runtime.pythonExe)
            proc.arguments = ["-m", "better_me.cli", "wechat", "status"]
            proc.currentDirectoryURL = root
            proc.environment = runtime.env
            let pipe = Pipe()
            proc.standardOutput = pipe
            proc.standardError = pipe
            do {
                try proc.run()
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                proc.waitUntilExit()
                let text = String(data: data, encoding: .utf8) ?? ""
                if let obj = parseJSONFromOutput(text) {
                    let ready = (obj["ready"] as? Bool) ?? false
                    let binFound = (obj["binary_found"] as? Bool) ?? !((obj["binary"] as? String) ?? "").isEmpty
                    let keysReady = (obj["keys_ready"] as? Bool) ?? false
                    let decReady = (obj["decrypted_ready"] as? Bool) ?? false
                    if ready {
                        completion(true, "● 本地微信只读连接正常，可直接同步")
                    } else if !binFound {
                        completion(false, "○ 未安装微信同步组件，请点击「一键配置微信」自动安装")
                    } else if !keysReady {
                        completion(false, "○ 尚未获取本机只读密钥，请点击「一键配置微信」（无需关 SIP）")
                    } else if !decReady {
                        completion(false, "○ 密钥已就绪，请点击「一键配置微信」完成首次同步")
                    } else {
                        completion(false, "○ 尚未就绪，请点击「一键配置微信」重试")
                    }
                } else {
                    completion(false, "○ 暂无法读取微信状态，请打开「后台日志」排查")
                }
            } catch {
                completion(false, "✗ \(error.localizedDescription)")
            }
        }
    }

    private func runWechatOneClickSetup(completion: @escaping (Bool, String) -> Void) {
        runCLISequence(
            commands: [["-m", "better_me.cli", "wechat", "setup", "--timeout", "180"]],
            label: "配置微信只读"
        ) { [weak self] ok, output in
            if let obj = parseJSONFromOutput(output) {
                let isOK = (obj["ok"] as? Bool) ?? ok
                if isOK {
                    let wxid = ((obj["active_wxid"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
                    let msg = wxid.isEmpty ? "本地微信只读已就绪，可直接同步与冷启动" : "微信只读已就绪（\(wxid)），可直接同步"
                    self?.toastPresenter.show(
                        title: "Better Me 微信配置完成",
                        body: "本地微信只读采集已打通，现在可以在配置向导中点击「开始历史冷启动」。"
                    )
                    completion(true, msg)
                    return
                }
                let err = ((obj["error"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                if !err.isEmpty {
                    completion(false, err)
                    return
                }
            }
            if ok {
                self?.toastPresenter.show(
                    title: "Better Me 微信配置完成",
                    body: "本地微信只读采集已打通，现在可以直接同步或执行历史冷启动。"
                )
                completion(true, "本地微信只读已就绪")
            } else {
                let tail = output.components(separatedBy: .newlines).last ?? "请打开后台日志查看详细信息"
                completion(false, String(tail.prefix(240)))
            }
        }
    }

    private func runFeishuAuth(completion: ((Bool, String) -> Void)? = nil) {
        cancelActiveOAuthProcess()
        runCLISequence(
            commands: [["-m", "better_me.cli", "feishu", "auth", "--timeout", "180"]],
            label: "等待飞书授权",
            trackAsOAuth: true
        ) { [weak self] ok, output in
            if ok {
                self?.toastPresenter.show(
                    title: "Better Me 飞书授权成功",
                    body: "已绑定飞书账号，点击本通知可直接打开飞书开始对话。"
                )
                completion?(true, "飞书授权成功")
            } else {
                let tail = output.components(separatedBy: .newlines).last ?? "请稍后重试"
                let shortErr = String(tail.prefix(90))
                self?.toastPresenter.show(
                    title: "Better Me 飞书授权未完成",
                    body: shortErr
                )
                completion?(false, "飞书授权未完成：\(shortErr)")
            }
        }
    }

    private func runBootstrapAll(days: Int, completion: ((Bool, String) -> Void)? = nil) {
        let dotenv = loadDotEnv(at: projectRoot.appendingPathComponent(".env"))
        let fsTokens = readJSONDict(at: stateDir.appendingPathComponent("feishu_tokens.json")) ?? [:]
        let fsAuth = !((fsTokens["access_token"] as? String) ?? "").isEmpty
            || !((fsTokens["refresh_token"] as? String) ?? "").isEmpty
        let wxEnabled = isTruthy(dotenv["BETTER_ME_WECHAT_ENABLED"])

        var cmds: [[String]] = []
        var sourcesLabel: [String] = []
        if fsAuth {
            cmds.append(["-m", "better_me.cli", "feishu", "bootstrap", "--days", "\(days)"])
            sourcesLabel.append("飞书")
        }
        if wxEnabled {
            cmds.append(["-m", "better_me.cli", "wechat", "bootstrap", "--days", "\(days)"])
            sourcesLabel.append("微信")
        }
        guard !cmds.isEmpty else {
            toastPresenter.show(
                title: "尚未就绪，无法冷启动",
                body: "请先完成飞书授权或启用微信只读，再点击开始历史冷启动。"
            )
            completion?(false, "请先完成飞书授权或启用微信只读")
            return
        }
        // Pull only in foreground; the running daemon digests historical batches in the background
        // (newest-first) while preempting immediately for real-time new messages.
        let labelText = "\(sourcesLabel.joined(separator: "与")) \(days) 天冷启动"
        runCLISequence(commands: cmds, label: "\(labelText)拉取") { [weak self] ok, _ in
            guard let self else { return }
            let snap = loadDigestProgressSnapshot(workspaceDir: self.workspaceDir, stateDir: self.stateDir)
            if !ok {
                self.toastPresenter.show(
                    title: "\(labelText)拉取未完全成功",
                    body: "请检查飞书授权或微信权限后重试。"
                )
                completion?(false, "\(labelText)拉取未完全成功，请查看诊断日志")
                return
            }
            if snap.totalInbox > 0 {
                let pendingCount = snap.bootstrapCount > 0 ? snap.bootstrapCount : snap.totalInbox
                self.toastPresenter.show(
                    title: "\(labelText)拉取完成（后台消化中）",
                    body: "已拉取 \(pendingCount) 批历史记录，后台将由近及远分批消化（实时新消息会自动插队）；可在菜单栏查看消化进度。"
                )
                completion?(true, "历史拉取完成，后台消化中（待消化 \(pendingCount) 批，实时消息优先插队）")
            } else {
                self.toastPresenter.show(
                    title: "\(labelText)完成",
                    body: "近 \(days) 天历史记录已全部同步，无需额外后台消化。"
                )
                completion?(true, "\(labelText)已完成")
            }
        }
    }

    // MARK: - Menu Actions

    @objc private func onOpenSettings() { openSettingsWindow() }
    @objc private func onOpenActivityLog() { openActivityLogWindow() }
    @objc private func onOpenFeishu() { _ = openFeishuApp() }

    @objc private func onSyncNow() {
        let dotenv = loadDotEnv(at: projectRoot.appendingPathComponent(".env"))
        var cmds: [[String]] = [["-m", "better_me.cli", "feishu", "sync"]]
        if isTruthy(dotenv["BETTER_ME_WECHAT_ENABLED"]) {
            cmds.append(["-m", "better_me.cli", "wechat", "sync"])
        }
        runCLISequence(commands: cmds, label: "同步最新消息") { [weak self] ok, _ in
            guard let self else { return }
            let snap = loadDigestProgressSnapshot(workspaceDir: self.workspaceDir, stateDir: self.stateDir)
            if !ok {
                self.toastPresenter.show(
                    title: "Better Me 同步异常",
                    body: "请打开偏好设置检查飞书或微信连接状态。"
                )
                return
            }
            let body: String
            if snap.realtimeCount > 0 {
                body = "已拉取 \(snap.realtimeCount) 条最新实时消息，后台正在优先插队消化。"
            } else if snap.bootstrapCount > 0 {
                body = "暂无新实时消息；后台正在继续消化剩余 \(snap.bootstrapCount) 批历史记录。"
            } else {
                body = "已同步最新消息与文档，当前无待消化积压。"
            }
            self.toastPresenter.show(
                title: "Better Me 同步完成",
                body: body
            )
        }
    }

    @objc private func onCheckAndUpdate() {
        if let busy = activeTaskLabel {
            toastPresenter.show(title: "正在执行「\(busy)」…", body: "请等待当前任务完成后再检查更新。")
            return
        }
        let label = "检查并更新"
        activeTaskLabel = label
        updateServiceStatusUI()

        var gitExtraEnv: [String: String] = ["GIT_TERMINAL_PROMPT": "0"]
        if (ProcessInfo.processInfo.environment["GIT_SSH_COMMAND"] ?? "").isEmpty {
            gitExtraEnv["GIT_SSH_COMMAND"] = "ssh -o ConnectTimeout=15 -o BatchMode=yes"
        }
        let runtime = currentPythonAndEnv(extraEnv: gitExtraEnv)
        let root = projectRoot!
        let logFile = appLogURL!
        let gitExe = resolveExecutable(["/usr/bin/git", "/opt/homebrew/bin/git", "/usr/local/bin/git"]) ?? "/usr/bin/git"

        func runGit(_ args: [String], timeoutSec: TimeInterval = 45) -> (status: Int32, output: String, timedOut: Bool) {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: gitExe)
            proc.arguments = args
            proc.currentDirectoryURL = root
            proc.environment = runtime.env
            let pipe = Pipe()
            proc.standardOutput = pipe
            proc.standardError = pipe
            do {
                try proc.run()
                let timedOutLock = NSLock()
                var didTimeout = false
                var didExit = false
                let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
                timer.schedule(deadline: .now() + timeoutSec)
                timer.setEventHandler {
                    timedOutLock.lock()
                    if didExit {
                        timedOutLock.unlock()
                        return
                    }
                    didTimeout = true
                    timedOutLock.unlock()
                    let pid = proc.processIdentifier
                    if pid > 0 {
                        proc.terminate()
                        // Close pipe write-end reader unblock fallback after short grace if grandchild holds pipe
                        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 2.0) {
                            timedOutLock.lock()
                            let exited = didExit
                            timedOutLock.unlock()
                            if !exited {
                                kill(pid, SIGKILL)
                                try? pipe.fileHandleForReading.close()
                            }
                        }
                    }
                }
                timer.resume()
                let data = (try? pipe.fileHandleForReading.readToEnd()) ?? Data()
                proc.waitUntilExit()
                timedOutLock.lock()
                didExit = true
                let timedOut = didTimeout
                timedOutLock.unlock()
                timer.cancel()
                let text = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
                return (proc.terminationStatus, text, timedOut)
            } catch {
                return (-1, error.localizedDescription, false)
            }
        }

        func lastNonEmptyLine(_ text: String, fallback: String) -> String {
            let lines = text
                .replacingOccurrences(of: "\r", with: "\n")
                .components(separatedBy: .newlines)
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
            return lines.last ?? fallback
        }

        func finish(title: String, body: String) {
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                if self.activeTaskLabel == label { self.activeTaskLabel = nil }
                self.updateServiceStatusUI()
                self.refreshLocalState()
                self.toastPresenter.show(title: title, body: body)
            }
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            appendAppLog(at: logFile, message: "[action:\(label)] checking git status and pulling latest code...")

            let dirtyRes = runGit(["status", "--porcelain", "--untracked-files=no"], timeoutSec: 15)
            if dirtyRes.status != 0 {
                let err = lastNonEmptyLine(dirtyRes.output, fallback: "无法读取 Git 仓库状态")
                appendAppLog(at: logFile, message: "[action:\(label)] git status failed: \(dirtyRes.output.suffix(300))")
                finish(title: "检查更新失败", body: String(err.prefix(120)))
                return
            }
            if !dirtyRes.output.isEmpty {
                appendAppLog(at: logFile, message: "[action:\(label)] aborted: local uncommitted changes exist")
                finish(
                    title: "暂未更新：本地有未提交修改",
                    body: "请先提交或暂存本地代码修改，再点击「检查并更新代码」。"
                )
                return
            }

            let beforeHead = runGit(["rev-parse", "--short", "HEAD"], timeoutSec: 10).output
            let pullRes = runGit(["pull", "--rebase"], timeoutSec: 60)
            if pullRes.status != 0 {
                appendAppLog(at: logFile, message: "[action:\(label)] git pull --rebase failed (exit \(pullRes.status), timedOut=\(pullRes.timedOut)): \(pullRes.output.suffix(400))")
                let fm = FileManager.default
                let rebaseMerge = root.appendingPathComponent(".git/rebase-merge").path
                let rebaseApply = root.appendingPathComponent(".git/rebase-apply").path
                if fm.fileExists(atPath: rebaseMerge) || fm.fileExists(atPath: rebaseApply) {
                    _ = runGit(["rebase", "--abort"], timeoutSec: 15)
                    appendAppLog(at: logFile, message: "[action:\(label)] aborted incomplete rebase to keep repo clean")
                }
                let errBody = pullRes.timedOut
                    ? "连接代码仓库超时，请检查网络或公司 VPN 后重试。"
                    : String(lastNonEmptyLine(pullRes.output, fallback: "拉取失败，请检查网络或 Git 权限").prefix(120))
                finish(title: "更新失败", body: errBody)
                return
            }

            let afterHead = runGit(["rev-parse", "--short", "HEAD"], timeoutSec: 10).output
            if !beforeHead.isEmpty && beforeHead == afterHead {
                appendAppLog(at: logFile, message: "[action:\(label)] already up to date at \(afterHead)")
                finish(title: "Better Me 已是最新版本", body: "当前版本 \(afterHead)，无需重启。")
                return
            }

            var diffFiles: [String] = []
            var commits: [String] = []
            if !beforeHead.isEmpty && !afterHead.isEmpty {
                diffFiles = runGit(["diff", "--name-only", "\(beforeHead)..\(afterHead)"], timeoutSec: 15).output
                    .components(separatedBy: .newlines)
                    .filter { !$0.isEmpty }
                commits = runGit(["log", "--oneline", "\(beforeHead)..\(afterHead)"], timeoutSec: 15).output
                    .components(separatedBy: .newlines)
                    .filter { !$0.isEmpty }
            }
            let needsAppRebuild = diffFiles.contains { $0.hasPrefix("macos/") }

            appendAppLog(
                at: logFile,
                message: "[action:\(label)] updated \(beforeHead) -> \(afterHead) (\(commits.count) commits, macos_changed=\(needsAppRebuild)); restarting services..."
            )
            self.buildAndStartServices()

            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                let countStr = commits.isEmpty ? "" : "（新增 \(commits.count) 条提交）"
                if needsAppRebuild {
                    finish(
                        title: "Better Me 已更新到 \(afterHead)",
                        body: "后台服务已重启\(countStr)。本次含菜单栏壳改动，如需新界面请重编 Better Me.app。"
                    )
                } else {
                    finish(
                        title: "Better Me 已更新到 \(afterHead)",
                        body: "已拉取最新代码\(countStr)并自动重启后台服务。"
                    )
                }
            }
        }
    }

    @objc private func onRestartServices() {
        if let busy = activeTaskLabel {
            toastPresenter.show(title: "正在执行「\(busy)」…", body: "请等待当前任务完成后再重启服务。")
            return
        }
        activeTaskLabel = "重启服务"
        updateServiceStatusUI()
        buildAndStartServicesAsync { [weak self] in
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                guard let self else { return }
                if self.activeTaskLabel == "重启服务" { self.activeTaskLabel = nil }
                self.updateServiceStatusUI()
                self.refreshLocalState()
            }
        }
    }

    @objc private func onQuit() {
        toastWatcher?.stop()
        cancelActiveOAuthProcess()
        stopAllServices(markShutdown: true)
        NSApp.terminate(nil)
    }
}

// MARK: - Main Entry

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = BetterMeAppDelegate()
app.delegate = delegate
app.run()
