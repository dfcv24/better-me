import Cocoa
import Foundation
import QuartzCore

// MARK: - Helpers & Formatting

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

private func edgeHomeDirectory() -> String {
    let envHome = ProcessInfo.processInfo.environment["BETTER_ME_EDGE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    return envHome.isEmpty ? "\(NSHomeDirectory())/.better-me-edge" : envHome
}

private func nowTimeLabel() -> String {
    let fmt = DateFormatter()
    fmt.dateFormat = "HH:mm:ss"
    return fmt.string(from: Date())
}

private func shortIsoTime(_ raw: String) -> String {
    let clean = raw.trimmingCharacters(in: .whitespacesAndNewlines).replacingOccurrences(of: "T", with: " ")
    if clean.count >= 16 {
        return String(clean.prefix(16).dropFirst(5)) // MM-DD HH:mm
    }
    return clean
}

private func friendlySourceName(_ raw: String) -> String {
    switch raw {
    case "wechat": return "微信"
    case "wechat:contacts": return "微信联系人"
    case "agent:antigravity": return "Antigravity"
    case "agent:codex": return "Codex"
    case "agent:claude_code": return "Claude Code"
    default:
        if raw.hasPrefix("git:") {
            return "Git · \(raw.dropFirst(4))"
        }
        return raw
    }
}

private func friendlyRoutingMode(_ raw: String) -> String {
    switch raw {
    case "inbox": return "已进大脑收件箱"
    case "sample": return "已抽样探路"
    case "archive_direct": return "已无损归档"
    case "reopen": return "发言重激活"
    case "accepted": return "已接收"
    case "duplicate": return "已去重"
    case "merged": return "已入图谱"
    default: return raw.isEmpty ? "已上传" : raw
    }
}

private func makeLabel(
    _ text: String,
    size: CGFloat = 12,
    weight: NSFont.Weight = .regular,
    color: NSColor = .labelColor
) -> NSTextField {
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
    box.contentViewMargins = NSSize(width: 12, height: 10)
    return box
}

private func configureScrollableTextView(_ tv: NSTextView, width: CGFloat, height: CGFloat, font: NSFont) {
    tv.frame = NSRect(x: 0, y: 0, width: width, height: height)
    tv.minSize = NSSize(width: 0, height: height)
    tv.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
    tv.isVerticallyResizable = true
    tv.isHorizontallyResizable = false
    tv.autoresizingMask = [.width]
    tv.textContainer?.containerSize = NSSize(width: max(100, width - 16), height: CGFloat.greatestFiniteMagnitude)
    tv.textContainer?.widthTracksTextView = true
    tv.isEditable = false
    tv.isSelectable = true
    tv.font = font
    tv.textContainerInset = NSSize(width: 8, height: 8)
}

// MARK: - Native App Badge View

private final class EdgeBadgeView: NSView {
    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        let circleRect = bounds.insetBy(dx: 1, dy: 1)
        let path = NSBezierPath(ovalIn: circleRect)
        let grad = NSGradient(
            starting: NSColor(calibratedRed: 0.12, green: 0.20, blue: 0.40, alpha: 1.0),
            ending: NSColor(calibratedRed: 0.24, green: 0.48, blue: 0.92, alpha: 1.0)
        )
        grad?.draw(in: path, angle: -45)
        NSColor(calibratedWhite: 1.0, alpha: 0.28).setStroke()
        path.lineWidth = 1.0
        path.stroke()

        let cfg = NSImage.SymbolConfiguration(pointSize: bounds.width * 0.44, weight: .semibold)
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

// MARK: - Native Clickable Glass Toast (Interactive Outbox Actions, Zero Web/Subprocess)

private final class ToastHoverView: NSView {
    var onBodyClick: (() -> Void)?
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
    override func mouseUp(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        if let hit = hitTest(pt), hit is NSButton {
            return
        }
        onBodyClick?()
    }
}

final class EdgeToastPresenter: NSObject {
    private var panel: NSPanel?
    private var dismissTimer: Timer?
    private var isHovered = false
    private var activeItemId: String = ""

    var onFeedbackAction: ((String, String) -> Void)?
    var onOpenChat: (() -> Void)?

    func show(itemId: String, title: String, body: String, actions: [String]) {
        DispatchQueue.main.async { [weak self] in
            self?.presentOnMain(itemId: itemId, title: title, body: body, actions: actions)
        }
    }

    func dismissIfMatching(itemId: String) {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            if !itemId.isEmpty && self.activeItemId == itemId {
                self.dismissNow()
            }
        }
    }

    private func presentOnMain(itemId: String, title: String, body: String, actions: [String]) {
        dismissTimer?.invalidate()
        panel?.orderOut(nil)
        panel = nil
        isHovered = false
        activeItemId = itemId

        let mouse = NSEvent.mouseLocation
        let targetScreen = NSScreen.screens.first(where: { $0.frame.contains(mouse) })
            ?? NSScreen.main
            ?? NSScreen.screens.first
        guard let screen = targetScreen else { return }
        let vis = screen.visibleFrame

        let hasButtons = !itemId.isEmpty && !actions.isEmpty
        let w: CGFloat = 376
        let h: CGFloat = hasButtons ? 116 : 84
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

        let root = ToastHoverView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        root.wantsLayer = true
        root.layer?.cornerRadius = 16
        root.layer?.masksToBounds = true
        root.layer?.borderWidth = 0.75
        root.layer?.borderColor = NSColor.labelColor.withAlphaComponent(0.14).cgColor

        let glass = NSVisualEffectView(frame: root.bounds)
        glass.material = .hudWindow
        glass.blendingMode = .behindWindow
        glass.state = .active
        glass.autoresizingMask = [.width, .height]
        root.addSubview(glass)

        let badgeSize: CGFloat = 38
        let badgeY: CGFloat = hasButtons ? (h - 14 - badgeSize) : ((h - badgeSize) / 2.0)
        let badge = EdgeBadgeView(frame: NSRect(x: 14, y: badgeY, width: badgeSize, height: badgeSize))
        root.addSubview(badge)

        let textX: CGFloat = 62
        let titleLbl = NSTextField(labelWithString: title.isEmpty ? "Better Me" : title)
        titleLbl.frame = NSRect(x: textX, y: h - 30, width: w - textX - 30, height: 18)
        titleLbl.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        titleLbl.textColor = .labelColor
        titleLbl.lineBreakMode = .byTruncatingTail
        titleLbl.maximumNumberOfLines = 1
        root.addSubview(titleLbl)

        let bodyY: CGFloat = hasButtons ? 42 : 10
        let bodyLbl = NSTextField(wrappingLabelWithString: body)
        bodyLbl.frame = NSRect(x: textX, y: bodyY, width: w - textX - 16, height: 38)
        bodyLbl.font = NSFont.systemFont(ofSize: 12, weight: .regular)
        bodyLbl.textColor = .secondaryLabelColor
        bodyLbl.usesSingleLineMode = false
        bodyLbl.maximumNumberOfLines = 2
        bodyLbl.lineBreakMode = .byWordWrapping
        bodyLbl.cell?.wraps = true
        bodyLbl.cell?.truncatesLastVisibleLine = true
        root.addSubview(bodyLbl)

        let closeBtn = NSButton(frame: NSRect(x: w - 26, y: h - 26, width: 18, height: 18))
        closeBtn.title = "✕"
        closeBtn.isBordered = false
        closeBtn.font = NSFont.systemFont(ofSize: 10, weight: .semibold)
        closeBtn.contentTintColor = NSColor.secondaryLabelColor.withAlphaComponent(0.8)
        closeBtn.target = self
        closeBtn.action = #selector(dismissNow)
        root.addSubview(closeBtn)

        if hasButtons {
            let labelMap: [String: String] = [
                "accept": "批准",
                "done": "完成",
                "defer": "稍后",
                "dismiss": "忽略",
            ]
            var bx: CGFloat = textX
            for act in actions.prefix(3) {
                let btnTitle = labelMap[act] ?? act
                let btn = NSButton(title: btnTitle, target: self, action: #selector(handleActionButton(_:)))
                btn.identifier = NSUserInterfaceItemIdentifier(act)
                btn.bezelStyle = .rounded
                btn.controlSize = .small
                btn.frame = NSRect(x: bx, y: 10, width: 68, height: 22)
                root.addSubview(btn)
                bx += 74
            }
        }

        root.onHoverChanged = { [weak self] hovered in
            self?.isHovered = hovered
            if hovered {
                self?.dismissTimer?.invalidate()
            } else {
                self?.scheduleDismiss(after: 4.0)
            }
        }
        root.onBodyClick = { [weak self] in
            self?.dismissNow()
            self?.onOpenChat?()
        }

        p.contentView = root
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
        scheduleDismiss(after: hasButtons ? 11.0 : 7.0)
    }

    @objc private func handleActionButton(_ sender: NSButton) {
        let act = sender.identifier?.rawValue ?? ""
        let itemId = activeItemId
        dismissNow()
        if !itemId.isEmpty && !act.isEmpty {
            onFeedbackAction?(itemId, act)
        }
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
        activeItemId = ""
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

// MARK: - Headless Edge IPC Bridge (Zero HTTP Ports)

final class EdgeIPCBridge {
    private var process: Process?
    private var stdinPipe: Pipe?
    private var stdoutPipe: Pipe?
    private var stderrPipe: Pipe?
    private var stdoutBuffer = Data()
    private var stderrBuffer = Data()

    private let ioQueue = DispatchQueue(label: "com.better-me.edge.ipc")
    private var nextReqId: Int = 1
    private var pendingCallbacks: [String: (Result<[String: Any], Error>) -> Void] = [:]

    private var isIntentionalStop = false
    private var activeRuntimePath: String? = nil
    private var failedRuntimePaths: Set<String> = []

    var onReady: (([String: Any]) -> Void)?
    var onEvent: ((String, [String: Any]) -> Void)?
    var onLog: ((String) -> Void)?
    var onEngineStopped: ((Int32) -> Void)?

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

    private func resolveActiveRuntimePath() -> String? {
        let bundledVer = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "0.0.0"
        let ptrPath = "\(edgeHomeDirectory())/runtime/active.json"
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
        let ptrPath = "\(edgeHomeDirectory())/runtime/active.json"
        try? FileManager.default.removeItem(atPath: ptrPath)
    }

    func start() {
        stop()
        guard let resDir = Bundle.main.resourcePath else { return }
        let bundledSrcDir = "\(resDir)/edge_src"
        let hotPath = resolveActiveRuntimePath()
        activeRuntimePath = hotPath
        let pythonPath = hotPath != nil ? "\(hotPath!):\(bundledSrcDir)" : bundledSrcDir

        let proc = Process()
        let inPipe = Pipe()
        let outPipe = Pipe()
        let errPipe = Pipe()

        proc.executableURL = URL(fileURLWithPath: resolvePython())
        proc.arguments = ["-m", "better_me_edge.cli", "ipc"]
        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = pythonPath
        env["PYTHONUNBUFFERED"] = "1"
        env["BETTER_ME_MANAGED_BY_APP"] = "1"
        let extraPaths = "\(NSHomeDirectory())/.local/bin:/opt/homebrew/bin:/usr/local/bin"
        env["PATH"] = "\(extraPaths):\(env["PATH"] ?? "/usr/bin:/bin")"
        proc.environment = env

        let launchedAt = Date()
        isIntentionalStop = false
        stdoutBuffer = Data()
        stderrBuffer = Data()

        outPipe.fileHandleForReading.readabilityHandler = { [weak self] fh in
            let chunk = fh.availableData
            if chunk.isEmpty {
                fh.readabilityHandler = nil
                return
            }
            self?.ioQueue.async {
                self?.consumeStdoutChunk(chunk)
            }
        }

        errPipe.fileHandleForReading.readabilityHandler = { [weak self] fh in
            let chunk = fh.availableData
            if chunk.isEmpty {
                fh.readabilityHandler = nil
                return
            }
            self?.ioQueue.async {
                self?.consumeStderrChunk(chunk)
            }
        }

        proc.terminationHandler = { [weak self] finishedProc in
            DispatchQueue.main.async {
                guard let self else { return }
                self.failAllPending("后台引擎已重启或停止")
                if self.isIntentionalStop { return }
                let code = finishedProc.terminationStatus
                if code == 42 {
                    self.emitLog("检测到热更新完成（退出码 42），正在原地重启后台引擎…")
                    self.start()
                    return
                }
                let elapsed = Date().timeIntervalSince(launchedAt)
                if code != 0, elapsed < 5.0, let badRuntime = self.activeRuntimePath {
                    self.emitLog("热更新版本启动异常（退出码 \(code)），自动回滚到内置稳定版本…")
                    self.failedRuntimePaths.insert(badRuntime)
                    self.clearBrokenRuntimePointer()
                    self.start()
                    return
                }
                self.emitLog("后台采集引擎已退出（退出码 \(code)）")
                self.onEngineStopped?(code)
            }
        }

        do {
            try proc.run()
            self.process = proc
            self.stdinPipe = inPipe
            self.stdoutPipe = outPipe
            self.stderrPipe = errPipe
            emitLog("已启动无头 Edge 核心（IPC 管道模式，零本地 HTTP 端口）")
        } catch {
            emitLog("启动 Edge 核心失败：\(error.localizedDescription)")
        }
    }

    func stop() {
        isIntentionalStop = true
        stdoutPipe?.fileHandleForReading.readabilityHandler = nil
        stderrPipe?.fileHandleForReading.readabilityHandler = nil
        try? stdinPipe?.fileHandleForWriting.close()
        if let proc = self.process, proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(2.5)
            while proc.isRunning && Date() < deadline { usleep(50_000) }
            if proc.isRunning { kill(proc.processIdentifier, SIGKILL) }
        }
        self.process = nil
        self.stdinPipe = nil
        self.stdoutPipe = nil
        self.stderrPipe = nil
        failAllPending("Engine stopped")
    }

    func call(
        _ method: String,
        params: [String: Any] = [:],
        completion: @escaping (Result<[String: Any], Error>) -> Void
    ) {
        ioQueue.async { [weak self] in
            guard let self else { return }
            guard let pipe = self.stdinPipe, self.process?.isRunning == true else {
                DispatchQueue.main.async {
                    completion(.failure(NSError(domain: "EdgeIPC", code: -1, userInfo: [NSLocalizedDescriptionKey: "后台引擎未运行"])))
                }
                return
            }
            let reqId = "req_\(self.nextReqId)"
            self.nextReqId += 1
            let reqObj: [String: Any] = ["id": reqId, "method": method, "params": params]
            guard let raw = try? JSONSerialization.data(withJSONObject: reqObj),
                  var line = String(data: raw, encoding: .utf8) else {
                DispatchQueue.main.async {
                    completion(.failure(NSError(domain: "EdgeIPC", code: -2, userInfo: [NSLocalizedDescriptionKey: "请求编码失败"])))
                }
                return
            }
            line.append("\n")
            self.pendingCallbacks[reqId] = completion
            do {
                try pipe.fileHandleForWriting.write(contentsOf: Data(line.utf8))
            } catch {
                self.pendingCallbacks.removeValue(forKey: reqId)
                DispatchQueue.main.async { completion(.failure(error)) }
            }
        }
    }

    private func consumeStdoutChunk(_ chunk: Data) {
        stdoutBuffer.append(chunk)
        while let nlIdx = stdoutBuffer.firstIndex(of: 0x0A) {
            let lineData = stdoutBuffer.subdata(in: stdoutBuffer.startIndex..<nlIdx)
            stdoutBuffer.removeSubrange(stdoutBuffer.startIndex...nlIdx)
            guard !lineData.isEmpty,
                  let obj = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
                continue
            }
            handleMessage(obj)
        }
    }

    private func consumeStderrChunk(_ chunk: Data) {
        stderrBuffer.append(chunk)
        while let nlIdx = stderrBuffer.firstIndex(of: 0x0A) {
            let lineData = stderrBuffer.subdata(in: stderrBuffer.startIndex..<nlIdx)
            stderrBuffer.removeSubrange(stderrBuffer.startIndex...nlIdx)
            if let text = String(data: lineData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines),
               !text.isEmpty {
                emitLog("[stderr] \(text)")
            }
        }
    }

    private func handleMessage(_ obj: [String: Any]) {
        let msgType = (obj["type"] as? String) ?? ""
        if msgType == "response" {
            let reqId = (obj["id"] as? String) ?? ""
            guard let cb = pendingCallbacks.removeValue(forKey: reqId) else { return }
            let ok = (obj["ok"] as? Bool) ?? false
            if ok {
                let res = (obj["result"] as? [String: Any]) ?? [:]
                DispatchQueue.main.async { cb(.success(res)) }
            } else {
                let errMsg = (obj["error"] as? String) ?? "未知错误"
                let err = NSError(domain: "EdgeIPC", code: 1, userInfo: [NSLocalizedDescriptionKey: errMsg])
                DispatchQueue.main.async { cb(.failure(err)) }
            }
            return
        }
        if msgType == "ready" {
            DispatchQueue.main.async { [weak self] in
                self?.onReady?(obj)
            }
            return
        }
        if msgType == "event" {
            let ename = (obj["event"] as? String) ?? ""
            let data = (obj["data"] as? [String: Any]) ?? [:]
            if ename == "log" {
                let msg = (data["message"] as? String) ?? ""
                if !msg.isEmpty { emitLog(msg) }
                return
            }
            DispatchQueue.main.async { [weak self] in
                self?.onEvent?(ename, data)
            }
        }
    }

    private func failAllPending(_ reason: String) {
        ioQueue.async { [weak self] in
            guard let self else { return }
            let cbs = self.pendingCallbacks
            self.pendingCallbacks.removeAll()
            let err = NSError(domain: "EdgeIPC", code: -3, userInfo: [NSLocalizedDescriptionKey: reason])
            DispatchQueue.main.async {
                for cb in cbs.values { cb(.failure(err)) }
            }
        }
    }

    private func emitLog(_ text: String) {
        let line = "[\(nowTimeLabel())] \(text)"
        DispatchQueue.main.async { [weak self] in
            self?.onLog?(line)
        }
    }
}

// MARK: - Native 5-Tab Transparent Edge Window (Zero WebView / Zero Browser)

final class EdgeMainWindowController: NSWindowController, NSTableViewDataSource, NSTableViewDelegate, NSTabViewDelegate, NSWindowDelegate {
    private let bridge: EdgeIPCBridge

    var onDigestMenuTextChanged: ((String?) -> Void)?

    private let tabView = NSTabView()
    private let headerVersionLabel = makeLabel("v…", size: 11, weight: .medium, color: .secondaryLabelColor)
    private let footerStatusLabel = makeLabel("就绪", size: 12, color: .secondaryLabelColor)
    private let footerSpinner = NSProgressIndicator()

    // Tab 1: Sources, Live Progress & Recent Imports
    private let brainDot = NSTextField(labelWithString: "●")
    private let brainStatusLbl = makeLabel("正在检测 Brain 连接…", size: 12, weight: .medium)
    private let feishuBadgeLbl = makeLabel("", size: 11, color: .secondaryLabelColor)
    private let digestStatusLbl = makeLabel("Brain 消化进度：等待连接…", size: 12, color: .secondaryLabelColor)
    private let digestProgressBar = NSProgressIndicator()

    private let liveProgressBar = NSProgressIndicator()
    private let liveProgressLbl = makeLabel("", size: 11, color: .systemBlue)

    private let wechatSourceDot = NSTextField(labelWithString: "●")
    private let wechatSourceLbl = makeLabel("微信 4.x 只读：检测中…", size: 12)
    private let agentsSourceDot = NSTextField(labelWithString: "●")
    private let agentsSourceLbl = makeLabel("桌面 Agent：检测中…", size: 12)
    private let gitSourceDot = NSTextField(labelWithString: "●")
    private let gitSourceLbl = makeLabel("Git 白名单：检测中…", size: 12)
    private let queueSourceDot = NSTextField(labelWithString: "●")
    private let queueSourceLbl = makeLabel("本地队列与累计上传：--", size: 12)

    private let updateStatusLbl = makeLabel("", size: 11, color: .secondaryLabelColor)
    private let historyRangeOptions: [(title: String, days: Int)] = [
        ("近 7 天", 7),
        ("近 30 天", 30),
        ("近 90 天", 90),
        ("近 1 年", 365),
        ("全部历史（不设上限）", 0),
    ]
    private let syncIntervalOptions: [(title: String, seconds: Int)] = [
        ("每 5 分钟", 300),
        ("每 10 分钟（默认）", 600),
        ("每 30 分钟", 1800),
        ("每 60 分钟", 3600),
    ]
    private let primarySyncBtn = NSButton(title: "开始首次同步", target: nil, action: nil)
    private let historyRangePopup = NSPopUpButton()
    private let backfillNewBtn = NSButton(title: "补齐新源历史", target: nil, action: nil)
    private let hotUpdateBtn = NSButton(title: "一键热更新", target: nil, action: nil)
    private let settingsHistoryPopup = NSPopUpButton()
    private let syncIntervalPopup = NSPopUpButton()
    private var initialSyncCompleted = false
    private var pendingHotUpdateVersion: String? = nil

    private let recentTable = NSTableView()
    private var recentImports: [[String: Any]] = []

    // Tab 2: Brain Summary (What Brain actually understood & summarized)
    private let brainSegment = NSSegmentedControl(
        labels: ["当前活线程", "最近动态", "大脑消化记录", "群聊关注策略"],
        trackingMode: .selectOne,
        target: nil,
        action: nil
    )
    private let brainMetaLbl = makeLabel("点击「刷新大脑总结」查看 Brain 最新提炼的线程、记忆与群聊档位。", size: 11, color: .secondaryLabelColor)
    private let brainContentView = NSTextView()
    private var cachedOverview: [String: Any]?

    // Tab 3: Pairing & Privacy Settings
    private let pairUriField = NSTextField()
    private let deviceNameField = NSTextField()
    private let pairResultLbl = makeLabel("", size: 12, color: .secondaryLabelColor)
    private let unpairBtn = NSButton(title: "解除配对", target: nil, action: nil)

    private let agentLogsCheck = NSButton(checkboxWithTitle: "采集桌面 Agent 会话（Antigravity / Codex / Claude Code，自动降噪脱敏）", target: nil, action: nil)
    private let gitDocsCheck = NSButton(checkboxWithTitle: "采集白名单仓库 Git Commit 摘要与关键文档变更（绝不上传源码）", target: nil, action: nil)
    private let wechatCheck = NSButton(checkboxWithTitle: "启用微信 4.x 本地只读采集（需授予 macOS 完全磁盘访问权限）", target: nil, action: nil)
    private let notifyCheck = NSButton(checkboxWithTitle: "接收 Brain 实时推送（原生毛玻璃交互通知）", target: nil, action: nil)

    private let projectPathField = NSTextField()
    private let projectPolicyPopup = NSPopUpButton()
    private let projectGitCheck = NSButton(checkboxWithTitle: "监控 Git 摘要", target: nil, action: nil)
    private let projectTable = NSTableView()
    private var projectRules: [[String: Any]] = []

    // Tab 4: Quick Chat
    private let pocketBannerLbl = makeLabel("", size: 12, weight: .medium, color: .systemBlue)
    private let chatTextView = NSTextView()
    private let chatInputField = NSTextField()
    private let chatSendBtn = NSButton(title: "发送", target: nil, action: nil)

    // Tab 5: Logs
    private let logTextView = NSTextView()
    private var logLines: [String] = []

    private var isUpdatingUI = false

    init(bridge: EdgeIPCBridge) {
        self.bridge = bridge
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 740, height: 630),
            styleMask: [.titled, .closable, .miniaturizable],
            backing: .buffered,
            defer: false
        )
        win.title = "Better Me Edge · macOS 随身伴侣"
        win.isReleasedWhenClosed = false
        win.center()
        super.init(window: win)
        win.delegate = self
        buildUI(in: win)
    }

    required init?(coder: NSCoder) { fatalError() }

    func showTab(_ identifier: String) {
        tabView.selectTabViewItem(withIdentifier: identifier)
        showWindow(nil)
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
        if identifier == "brain" {
            refreshBrainOverview()
        }
    }

    func fillPairingURI(_ uri: String) {
        pairUriField.stringValue = uri
        showTab("settings")
        setFooter("已从配对链接填入配对串，点击「一键配对」即可绑定 Brain。")
    }

    func appendLog(_ line: String) {
        logLines.append(line)
        if logLines.count > 400 {
            logLines.removeFirst(logLines.count - 400)
        }
        logTextView.string = logLines.joined(separator: "\n")
        logTextView.scrollToEndOfDocument(nil)
    }

    func updatePocketCount(_ count: Int) {
        if count > 0 {
            pocketBannerLbl.stringValue = "Brain 兜里备料：有 \(count) 条备忘，发一句消息就会顺嘴带出。"
            pocketBannerLbl.isHidden = false
        } else {
            pocketBannerLbl.stringValue = ""
            pocketBannerLbl.isHidden = true
        }
    }

    func updateLiveProgress(_ data: [String: Any]) {
        let active = (data["active"] as? Bool) ?? false
        let pct = (data["percent"] as? NSNumber)?.doubleValue ?? 0
        let detail = (data["detail"] as? String) ?? ""
        if active {
            liveProgressBar.isHidden = false
            liveProgressLbl.isHidden = false
            if pct > 0 {
                liveProgressBar.isIndeterminate = false
                liveProgressBar.doubleValue = min(100, max(0, pct))
            } else {
                liveProgressBar.isIndeterminate = true
                liveProgressBar.startAnimation(nil)
            }
            liveProgressLbl.stringValue = detail.isEmpty ? "正在执行同步任务…" : detail
            setFooter(liveProgressLbl.stringValue)
        } else {
            liveProgressBar.stopAnimation(nil)
            liveProgressBar.isHidden = true
            liveProgressLbl.isHidden = true
        }
    }

    func notifyEngineReady(version: String) {
        if !version.isEmpty {
            headerVersionLabel.stringValue = "v\(version)"
        }
        if let target = pendingHotUpdateVersion {
            pendingHotUpdateVersion = nil
            let shown = version.isEmpty ? target : version
            updateStatusLbl.stringValue = "✓ 热更新完成！当前已运行在 v\(shown)（权限与配置全部保留）"
            updateStatusLbl.textColor = .systemGreen
            hotUpdateBtn.isHidden = true
            setFooter("热更新成功，后台引擎已重启至 v\(shown)")
        }
    }

    func refreshStatus() {
        setBusy(true, message: "正在刷新接入状态与导入进度…")
        bridge.call("status") { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                self.applyStatusPayload(data)
            case .failure(let err):
                self.setFooter("状态刷新失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    func refreshBrainOverview() {
        setBusy(true, message: "正在从 Brain 拉取最新总结与记忆快照…")
        bridge.call("brain_overview") { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                self.cachedOverview = data
                self.renderBrainOverview()
                self.setFooter("已刷新 Brain 最新总结")
            case .failure(let err):
                self.brainMetaLbl.stringValue = "拉取大脑总结失败：\(err.localizedDescription)"
                self.brainMetaLbl.textColor = .systemRed
                self.setFooter("拉取大脑总结失败", isError: true)
            }
        }
    }

    private func buildUI(in win: NSWindow) {
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 740, height: 630))
        win.contentView = root

        // Header
        let badge = EdgeBadgeView(frame: NSRect(x: 20, y: 574, width: 38, height: 38))
        root.addSubview(badge)

        let titleLbl = makeLabel("Better Me Edge", size: 16, weight: .semibold)
        titleLbl.frame = NSRect(x: 68, y: 592, width: 170, height: 20)
        root.addSubview(titleLbl)

        headerVersionLabel.frame = NSRect(x: 214, y: 594, width: 120, height: 16)
        root.addSubview(headerVersionLabel)

        let subLbl = makeLabel("macOS 原生伴侣 · 全透明采集与消化进度、实时核验大脑总结、原生交互推送", size: 12, color: .secondaryLabelColor)
        subLbl.frame = NSRect(x: 68, y: 573, width: 640, height: 16)
        root.addSubview(subLbl)

        // Tabs
        tabView.frame = NSRect(x: 18, y: 52, width: 704, height: 512)
        tabView.delegate = self
        root.addSubview(tabView)

        let t1 = NSTabViewItem(identifier: "overview")
        t1.label = "接入与进度"
        t1.view = buildOverviewTab()
        tabView.addTabViewItem(t1)

        let t2 = NSTabViewItem(identifier: "brain")
        t2.label = "大脑总结"
        t2.view = buildBrainSummaryTab()
        tabView.addTabViewItem(t2)

        let t3 = NSTabViewItem(identifier: "settings")
        t3.label = "配对与隐私"
        t3.view = buildSettingsTab()
        tabView.addTabViewItem(t3)

        let t4 = NSTabViewItem(identifier: "chat")
        t4.label = "快捷对话"
        t4.view = buildChatTab()
        tabView.addTabViewItem(t4)

        let t5 = NSTabViewItem(identifier: "logs")
        t5.label = "运行日志"
        t5.view = buildLogsTab()
        tabView.addTabViewItem(t5)

        // Footer
        let sep = NSBox(frame: NSRect(x: 0, y: 46, width: 740, height: 1))
        sep.boxType = .separator
        root.addSubview(sep)

        footerSpinner.style = .spinning
        footerSpinner.controlSize = .small
        footerSpinner.isDisplayedWhenStopped = false
        footerSpinner.frame = NSRect(x: 18, y: 15, width: 16, height: 16)
        root.addSubview(footerSpinner)

        footerStatusLabel.frame = NSRect(x: 40, y: 14, width: 550, height: 18)
        footerStatusLabel.lineBreakMode = .byTruncatingTail
        root.addSubview(footerStatusLabel)

        let copyMcpBtn = NSButton(title: "复制 MCP 配置", target: self, action: #selector(onCopyMCPClicked))
        copyMcpBtn.bezelStyle = .rounded
        copyMcpBtn.controlSize = .small
        copyMcpBtn.frame = NSRect(x: 606, y: 11, width: 116, height: 24)
        root.addSubview(copyMcpBtn)
    }

    func tabView(_ tabView: NSTabView, didSelect tabViewItem: NSTabViewItem?) {
        if (tabViewItem?.identifier as? String) == "brain" {
            refreshBrainOverview()
        }
    }

    // MARK: Tab 1 — Sources, Live Progress & Recent Imports

    private func buildOverviewTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 684, height: 468))

        // Card 1: Brain Connection & Digestion Progress
        let topCard = makeCard(frame: NSRect(x: 8, y: 332, width: 668, height: 128))
        v.addSubview(topCard)

        brainDot.font = NSFont.systemFont(ofSize: 13)
        brainDot.textColor = .systemGray
        brainDot.frame = NSRect(x: 14, y: 98, width: 16, height: 18)
        topCard.addSubview(brainDot)

        brainStatusLbl.frame = NSRect(x: 32, y: 98, width: 410, height: 18)
        brainStatusLbl.lineBreakMode = .byTruncatingTail
        topCard.addSubview(brainStatusLbl)

        feishuBadgeLbl.alignment = .right
        feishuBadgeLbl.frame = NSRect(x: 448, y: 99, width: 142, height: 16)
        topCard.addSubview(feishuBadgeLbl)

        let refBtn = NSButton(title: "刷新", target: self, action: #selector(onRefreshClicked))
        refBtn.bezelStyle = .rounded
        refBtn.controlSize = .small
        refBtn.frame = NSRect(x: 598, y: 96, width: 56, height: 22)
        topCard.addSubview(refBtn)

        digestStatusLbl.frame = NSRect(x: 32, y: 74, width: 620, height: 18)
        digestStatusLbl.lineBreakMode = .byTruncatingTail
        topCard.addSubview(digestStatusLbl)

        digestProgressBar.style = .bar
        digestProgressBar.isIndeterminate = false
        digestProgressBar.minValue = 0
        digestProgressBar.maxValue = 100
        digestProgressBar.doubleValue = 0
        digestProgressBar.frame = NSRect(x: 32, y: 54, width: 620, height: 12)
        topCard.addSubview(digestProgressBar)

        primarySyncBtn.target = self
        primarySyncBtn.action = #selector(onPrimarySyncClicked)
        primarySyncBtn.bezelStyle = .rounded
        primarySyncBtn.controlSize = .small
        primarySyncBtn.frame = NSRect(x: 14, y: 24, width: 108, height: 24)
        topCard.addSubview(primarySyncBtn)

        historyRangePopup.controlSize = .small
        historyRangePopup.font = NSFont.systemFont(ofSize: 11.5)
        historyRangePopup.addItems(withTitles: historyRangeOptions.map { $0.title })
        historyRangePopup.selectItem(at: 1) // default 30 days
        historyRangePopup.target = self
        historyRangePopup.action = #selector(onOverviewRangeChanged)
        historyRangePopup.frame = NSRect(x: 126, y: 24, width: 142, height: 24)
        topCard.addSubview(historyRangePopup)

        backfillNewBtn.target = self
        backfillNewBtn.action = #selector(onBackfillNewSourcesClicked)
        backfillNewBtn.bezelStyle = .rounded
        backfillNewBtn.controlSize = .small
        backfillNewBtn.isHidden = true
        backfillNewBtn.frame = NSRect(x: 274, y: 24, width: 102, height: 24)
        topCard.addSubview(backfillNewBtn)

        let seeBrainBtn = NSButton(title: "大脑总结 →", target: self, action: #selector(onJumpBrainTabClicked))
        seeBrainBtn.bezelStyle = .rounded
        seeBrainBtn.controlSize = .small
        seeBrainBtn.frame = NSRect(x: 382, y: 24, width: 92, height: 24)
        topCard.addSubview(seeBrainBtn)

        let updBtn = NSButton(title: "检查更新", target: self, action: #selector(onCheckUpdateClicked))
        updBtn.bezelStyle = .rounded
        updBtn.controlSize = .small
        updBtn.frame = NSRect(x: 480, y: 24, width: 72, height: 24)
        topCard.addSubview(updBtn)

        hotUpdateBtn.target = self
        hotUpdateBtn.action = #selector(onApplyUpdateClicked)
        hotUpdateBtn.bezelStyle = .rounded
        hotUpdateBtn.controlSize = .small
        hotUpdateBtn.isHidden = true
        hotUpdateBtn.frame = NSRect(x: 558, y: 24, width: 96, height: 24)
        topCard.addSubview(hotUpdateBtn)

        updateStatusLbl.frame = NSRect(x: 14, y: 6, width: 640, height: 15)
        updateStatusLbl.lineBreakMode = .byTruncatingTail
        topCard.addSubview(updateStatusLbl)

        // Card 2: Local Sources & Cumulative Import Totals
        let srcCard = makeCard(frame: NSRect(x: 8, y: 186, width: 668, height: 138))
        v.addSubview(srcCard)

        let sTitle = makeLabel("本机接入信息源与累计导入量", size: 13, weight: .semibold)
        sTitle.frame = NSRect(x: 14, y: 108, width: 280, height: 18)
        srcCard.addSubview(sTitle)

        let setupWxBtn = NSButton(title: "一键配置微信", target: self, action: #selector(onSetupWechatClicked))
        setupWxBtn.bezelStyle = .rounded
        setupWxBtn.controlSize = .small
        setupWxBtn.frame = NSRect(x: 426, y: 106, width: 98, height: 22)
        srcCard.addSubview(setupWxBtn)

        let fdaShortcutBtn = NSButton(title: "完全磁盘访问权限…", target: self, action: #selector(onOpenFDAClicked))
        fdaShortcutBtn.bezelStyle = .rounded
        fdaShortcutBtn.controlSize = .small
        fdaShortcutBtn.frame = NSRect(x: 530, y: 106, width: 124, height: 22)
        srcCard.addSubview(fdaShortcutBtn)

        let rows: [(NSTextField, NSTextField, CGFloat)] = [
            (wechatSourceDot, wechatSourceLbl, 82),
            (agentsSourceDot, agentsSourceLbl, 60),
            (gitSourceDot, gitSourceLbl, 38),
            (queueSourceDot, queueSourceLbl, 16),
        ]
        for (dot, lbl, y) in rows {
            dot.font = NSFont.systemFont(ofSize: 12)
            dot.textColor = .systemGray
            dot.frame = NSRect(x: 14, y: y, width: 16, height: 18)
            srcCard.addSubview(dot)
            lbl.frame = NSRect(x: 32, y: y, width: 622, height: 18)
            lbl.lineBreakMode = .byTruncatingTail
            srcCard.addSubview(lbl)
        }

        // Live progress strip (hidden when idle)
        liveProgressBar.style = .bar
        liveProgressBar.minValue = 0
        liveProgressBar.maxValue = 100
        liveProgressBar.isHidden = true
        liveProgressBar.frame = NSRect(x: 14, y: 168, width: 260, height: 12)
        v.addSubview(liveProgressBar)

        liveProgressLbl.isHidden = true
        liveProgressLbl.lineBreakMode = .byTruncatingTail
        liveProgressLbl.frame = NSRect(x: 282, y: 166, width: 394, height: 16)
        v.addSubview(liveProgressLbl)

        // Card 3: Recent Imported Items Feed
        let feedCard = makeCard(frame: NSRect(x: 8, y: 8, width: 668, height: 156))
        v.addSubview(feedCard)

        let fTitle = makeLabel("最近导入到 Brain 的内容明细（一眼确认采进了什么）", size: 12, weight: .semibold)
        fTitle.frame = NSRect(x: 14, y: 128, width: 420, height: 18)
        feedCard.addSubview(fTitle)

        let scroll = NSScrollView(frame: NSRect(x: 12, y: 10, width: 644, height: 112))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        let cTime = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("sent_at"))
        cTime.title = "时间"
        cTime.width = 88
        let cSrc = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("source"))
        cSrc.title = "来源"
        cSrc.width = 96
        let cTitle = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("title"))
        cTitle.title = "内容 / 群名 / 会话标题"
        cTitle.width = 278
        let cCnt = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("count"))
        cCnt.title = "数量"
        cCnt.width = 50
        let cRoute = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("route"))
        cRoute.title = "Brain 处理"
        cRoute.width = 104
        for col in [cTime, cSrc, cTitle, cCnt, cRoute] {
            recentTable.addTableColumn(col)
        }
        recentTable.dataSource = self
        recentTable.delegate = self
        recentTable.usesAlternatingRowBackgroundColors = true
        scroll.documentView = recentTable
        feedCard.addSubview(scroll)

        return v
    }

    // MARK: Tab 2 — Brain Summary (Transparency on what Brain actually learned)

    private func buildBrainSummaryTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 684, height: 468))

        brainSegment.selectedSegment = 0
        brainSegment.target = self
        brainSegment.action = #selector(onBrainSegmentChanged)
        brainSegment.frame = NSRect(x: 10, y: 428, width: 416, height: 28)
        v.addSubview(brainSegment)

        let refBtn = NSButton(title: "刷新总结", target: self, action: #selector(onRefreshBrainClicked))
        refBtn.bezelStyle = .rounded
        refBtn.controlSize = .small
        refBtn.frame = NSRect(x: 436, y: 430, width: 84, height: 24)
        v.addSubview(refBtn)

        let fixBtn = NSButton(title: "总结有偏差？去纠偏 →", target: self, action: #selector(onCorrectBrainClicked))
        fixBtn.bezelStyle = .rounded
        fixBtn.controlSize = .small
        fixBtn.frame = NSRect(x: 526, y: 430, width: 148, height: 24)
        v.addSubview(fixBtn)

        brainMetaLbl.frame = NSRect(x: 12, y: 404, width: 660, height: 18)
        brainMetaLbl.lineBreakMode = .byTruncatingTail
        v.addSubview(brainMetaLbl)

        let scroll = NSScrollView(frame: NSRect(x: 10, y: 12, width: 664, height: 386))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        configureScrollableTextView(brainContentView, width: 660, height: 382, font: NSFont.systemFont(ofSize: 12.5))
        brainContentView.string = "点击「刷新总结」加载 Brain 当前的活线程、最近动态、消化记录与群聊关注策略。"
        scroll.documentView = brainContentView
        v.addSubview(scroll)

        return v
    }

    // MARK: Tab 3 — Pairing & Privacy Settings

    private func buildSettingsTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 684, height: 468))

        // Pairing Card
        let pairCard = makeCard(frame: NSRect(x: 8, y: 318, width: 668, height: 142))
        v.addSubview(pairCard)

        let pTitle = makeLabel("配对 Better Me Brain", size: 13, weight: .semibold)
        pTitle.frame = NSRect(x: 14, y: 112, width: 240, height: 18)
        pairCard.addSubview(pTitle)

        pairUriField.placeholderString = "粘贴 Brain Setup 页生成的配对串（bm://pair?url=...&code=...）"
        pairUriField.usesSingleLineMode = true
        pairUriField.cell?.isScrollable = true
        pairUriField.target = self
        pairUriField.action = #selector(onPairClicked)
        pairUriField.frame = NSRect(x: 14, y: 80, width: 552, height: 24)
        pairCard.addSubview(pairUriField)

        let pasteUriBtn = NSButton(title: "从剪贴板粘贴", target: self, action: #selector(onPastePairUriClicked))
        pasteUriBtn.bezelStyle = .rounded
        pasteUriBtn.controlSize = .small
        pasteUriBtn.frame = NSRect(x: 572, y: 81, width: 82, height: 22)
        pairCard.addSubview(pasteUriBtn)

        deviceNameField.placeholderString = Host.current().localizedName ?? "My MacBook"
        deviceNameField.frame = NSRect(x: 14, y: 44, width: 380, height: 24)
        pairCard.addSubview(deviceNameField)

        let pairBtn = NSButton(title: "一键配对", target: self, action: #selector(onPairClicked))
        pairBtn.bezelStyle = .rounded
        pairBtn.frame = NSRect(x: 406, y: 42, width: 116, height: 28)
        pairCard.addSubview(pairBtn)

        unpairBtn.target = self
        unpairBtn.action = #selector(onUnpairClicked)
        unpairBtn.bezelStyle = .rounded
        unpairBtn.frame = NSRect(x: 530, y: 42, width: 120, height: 28)
        pairCard.addSubview(unpairBtn)

        pairResultLbl.frame = NSRect(x: 14, y: 12, width: 640, height: 20)
        pairResultLbl.lineBreakMode = .byTruncatingTail
        pairCard.addSubview(pairResultLbl)

        // Collectors Card
        let colCard = makeCard(frame: NSRect(x: 8, y: 190, width: 668, height: 120))
        v.addSubview(colCard)

        let cTitle = makeLabel("本机采集源、通知与增量周期（更改自动保存）", size: 13, weight: .semibold)
        cTitle.frame = NSRect(x: 14, y: 92, width: 320, height: 18)
        colCard.addSubview(cTitle)

        let intLbl = makeLabel("后台增量同步：", size: 11.5, color: .secondaryLabelColor)
        intLbl.frame = NSRect(x: 432, y: 93, width: 88, height: 16)
        colCard.addSubview(intLbl)

        syncIntervalPopup.controlSize = .small
        syncIntervalPopup.font = NSFont.systemFont(ofSize: 11.5)
        syncIntervalPopup.addItems(withTitles: syncIntervalOptions.map { $0.title })
        syncIntervalPopup.selectItem(at: 1) // default 10 minutes
        syncIntervalPopup.target = self
        syncIntervalPopup.action = #selector(onSettingsToggled)
        syncIntervalPopup.frame = NSRect(x: 520, y: 90, width: 134, height: 22)
        colCard.addSubview(syncIntervalPopup)

        agentLogsCheck.target = self
        agentLogsCheck.action = #selector(onSettingsToggled)
        agentLogsCheck.frame = NSRect(x: 14, y: 70, width: 640, height: 18)
        colCard.addSubview(agentLogsCheck)

        gitDocsCheck.target = self
        gitDocsCheck.action = #selector(onSettingsToggled)
        gitDocsCheck.frame = NSRect(x: 14, y: 48, width: 640, height: 18)
        colCard.addSubview(gitDocsCheck)

        wechatCheck.target = self
        wechatCheck.action = #selector(onSettingsToggled)
        wechatCheck.frame = NSRect(x: 14, y: 26, width: 470, height: 18)
        colCard.addSubview(wechatCheck)

        notifyCheck.target = self
        notifyCheck.action = #selector(onSettingsToggled)
        notifyCheck.frame = NSRect(x: 14, y: 4, width: 330, height: 18)
        colCard.addSubview(notifyCheck)

        settingsHistoryPopup.controlSize = .small
        settingsHistoryPopup.font = NSFont.systemFont(ofSize: 11.5)
        settingsHistoryPopup.addItems(withTitles: historyRangeOptions.map { $0.title })
        settingsHistoryPopup.selectItem(at: 1)
        settingsHistoryPopup.target = self
        settingsHistoryPopup.action = #selector(onSettingsRangeChanged)
        settingsHistoryPopup.frame = NSRect(x: 382, y: 3, width: 142, height: 22)
        colCard.addSubview(settingsHistoryPopup)

        let reInitBtn = NSButton(title: "重新导入历史…", target: self, action: #selector(onFullInitialSyncClicked))
        reInitBtn.bezelStyle = .rounded
        reInitBtn.controlSize = .small
        reInitBtn.frame = NSRect(x: 530, y: 4, width: 124, height: 22)
        colCard.addSubview(reInitBtn)

        // Project Privacy Card
        let projCard = makeCard(frame: NSRect(x: 8, y: 8, width: 668, height: 174))
        v.addSubview(projCard)

        let prTitle = makeLabel("项目隐私白名单与 Git 摘要监控", size: 13, weight: .semibold)
        prTitle.frame = NSRect(x: 14, y: 146, width: 320, height: 18)
        projCard.addSubview(prTitle)

        projectPathField.placeholderString = "/Users/you/code/my-project"
        projectPathField.frame = NSRect(x: 14, y: 116, width: 372, height: 24)
        projCard.addSubview(projectPathField)

        let pickBtn = NSButton(title: "选择目录…", target: self, action: #selector(onPickFolderClicked))
        pickBtn.bezelStyle = .rounded
        pickBtn.controlSize = .small
        pickBtn.frame = NSRect(x: 392, y: 117, width: 78, height: 22)
        projCard.addSubview(pickBtn)

        projectPolicyPopup.addItems(withTitles: ["normal", "local_only", "ignore"])
        projectPolicyPopup.frame = NSRect(x: 476, y: 115, width: 98, height: 24)
        projCard.addSubview(projectPolicyPopup)

        let saveRuleBtn = NSButton(title: "保存规则", target: self, action: #selector(onSaveProjectRuleClicked))
        saveRuleBtn.bezelStyle = .rounded
        saveRuleBtn.controlSize = .small
        saveRuleBtn.frame = NSRect(x: 580, y: 117, width: 74, height: 22)
        projCard.addSubview(saveRuleBtn)

        projectGitCheck.frame = NSRect(x: 14, y: 92, width: 260, height: 18)
        projCard.addSubview(projectGitCheck)

        let rmRuleBtn = NSButton(title: "删除选中", target: self, action: #selector(onRemoveProjectRuleClicked))
        rmRuleBtn.bezelStyle = .rounded
        rmRuleBtn.controlSize = .small
        rmRuleBtn.frame = NSRect(x: 580, y: 89, width: 74, height: 22)
        projCard.addSubview(rmRuleBtn)

        let scroll = NSScrollView(frame: NSRect(x: 14, y: 10, width: 640, height: 74))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        let cPath = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("path"))
        cPath.title = "本地目录"
        cPath.width = 435
        let cPol = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("policy"))
        cPol.title = "隐私策略"
        cPol.width = 96
        let cGit = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("git"))
        cGit.title = "Git 监控"
        cGit.width = 80
        projectTable.addTableColumn(cPath)
        projectTable.addTableColumn(cPol)
        projectTable.addTableColumn(cGit)
        projectTable.dataSource = self
        projectTable.delegate = self
        projectTable.usesAlternatingRowBackgroundColors = true
        scroll.documentView = projectTable
        projCard.addSubview(scroll)

        return v
    }

    // MARK: Tab 4 — Quick Chat

    private func buildChatTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 684, height: 468))

        pocketBannerLbl.frame = NSRect(x: 12, y: 440, width: 660, height: 18)
        pocketBannerLbl.isHidden = true
        v.addSubview(pocketBannerLbl)

        let scroll = NSScrollView(frame: NSRect(x: 10, y: 52, width: 664, height: 382))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        configureScrollableTextView(chatTextView, width: 660, height: 378, font: NSFont.systemFont(ofSize: 13))
        chatTextView.string = "在这里直接向你的 Better Me Brain 提问、纠偏总结，或随手确认待办。\n"
        scroll.documentView = chatTextView
        v.addSubview(scroll)

        chatInputField.placeholderString = "输入消息，回车发送给 Brain…"
        chatInputField.target = self
        chatInputField.action = #selector(onSendChatClicked)
        chatInputField.frame = NSRect(x: 10, y: 12, width: 570, height: 28)
        v.addSubview(chatInputField)

        chatSendBtn.target = self
        chatSendBtn.action = #selector(onSendChatClicked)
        chatSendBtn.bezelStyle = .rounded
        chatSendBtn.frame = NSRect(x: 588, y: 11, width: 86, height: 30)
        v.addSubview(chatSendBtn)

        return v
    }

    // MARK: Tab 5 — Activity Log

    private func buildLogsTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 684, height: 468))

        let scroll = NSScrollView(frame: NSRect(x: 10, y: 46, width: 664, height: 410))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        configureScrollableTextView(logTextView, width: 660, height: 406, font: NSFont.monospacedSystemFont(ofSize: 11, weight: .regular))
        scroll.documentView = logTextView
        v.addSubview(scroll)

        let clearBtn = NSButton(title: "清空显示", target: self, action: #selector(onClearLogsClicked))
        clearBtn.bezelStyle = .rounded
        clearBtn.controlSize = .small
        clearBtn.frame = NSRect(x: 10, y: 12, width: 86, height: 24)
        v.addSubview(clearBtn)

        let copyBtn = NSButton(title: "复制脱敏诊断报告", target: self, action: #selector(onCopyDiagClicked))
        copyBtn.bezelStyle = .rounded
        copyBtn.controlSize = .small
        copyBtn.frame = NSRect(x: 534, y: 12, width: 140, height: 24)
        v.addSubview(copyBtn)

        return v
    }

    // MARK: State Binding

    private func applyStatusPayload(_ data: [String: Any]) {
        isUpdatingUI = true
        defer { isUpdatingUI = false }

        if let ver = data["edge_version"] as? String {
            headerVersionLabel.stringValue = "v\(ver)"
        }
        if let pc = (data["pocket_count"] as? NSNumber)?.intValue {
            updatePocketCount(pc)
        }
        let doctor = (data["doctor"] as? [String: Any]) ?? [:]
        let checks = (doctor["checks"] as? [String: Any]) ?? [:]
        let imports = (doctor["imports"] as? [String: Any]) ?? [:]
        let bySource = (imports["by_source"] as? [String: Any]) ?? [:]

        func sourceStats(_ prefix: String, exact: Bool = false) -> (batches: Int, items: Int) {
            var b = 0
            var it = 0
            for (k, v) in bySource {
                let match = exact ? (k == prefix) : k.hasPrefix(prefix)
                if match, let dict = v as? [String: Any] {
                    b += (dict["batches"] as? NSNumber)?.intValue ?? 0
                    it += (dict["items"] as? NSNumber)?.intValue ?? 0
                }
            }
            return (b, it)
        }

        // 1. Brain + Cloud Sources + Brain Digest Progress
        let brain = (checks["brain"] as? [String: Any]) ?? [:]
        let bStatus = (brain["status"] as? String) ?? "red"
        let paired = (brain["paired"] as? Bool) ?? false
        let latency = (brain["latency_ms"] as? NSNumber)?.doubleValue ?? 0
        let brainVer = (brain["brain_version"] as? String) ?? ""
        let bErr = (brain["error"] as? String) ?? ""
        let lastWake = shortIsoTime((brain["last_wake_at"] as? String) ?? "")

        if bStatus == "green" {
            brainDot.textColor = .systemGreen
            let verPart = brainVer.isEmpty ? "" : " · Brain v\(brainVer)"
            brainStatusLbl.stringValue = "Brain 在线（\(Int(latency.rounded()))ms\(verPart)）"
        } else if paired {
            brainDot.textColor = .systemRed
            brainStatusLbl.stringValue = "Brain 离线 — \(bErr)"
        } else {
            brainDot.textColor = .systemOrange
            brainStatusLbl.stringValue = "尚未配对 Brain（请切到「配对与隐私」粘贴 bm://pair 配对串）"
        }
        unpairBtn.isEnabled = paired

        let cloudSources = (brain["cloud_sources"] as? [String: Any]) ?? [:]
        if let feishu = cloudSources["feishu"] as? [String: Any] {
            let fAuth = (feishu["authorized"] as? Bool) ?? false
            let fCfg = (feishu["configured"] as? Bool) ?? false
            feishuBadgeLbl.stringValue = fAuth ? "云端飞书：已授权" : (fCfg ? "云端飞书：待授权" : "云端飞书：未配置")
            feishuBadgeLbl.textColor = fAuth ? .systemGreen : .secondaryLabelColor
        } else {
            feishuBadgeLbl.stringValue = ""
        }

        let digest = (brain["digest_status"] as? [String: Any]) ?? [:]
        let bs = (digest["bootstrap"] as? [String: Any]) ?? [:]
        let bsInit = (bs["initial_total"] as? NSNumber)?.intValue ?? 0
        let bsDig = (bs["digested"] as? NSNumber)?.intValue ?? 0
        let bsRem = (digest["bootstrap_remaining"] as? NSNumber)?.intValue ?? 0
        let rtRem = (digest["realtime_remaining"] as? NSNumber)?.intValue ?? 0
        let totRem = (digest["total_remaining"] as? NSNumber)?.intValue ?? ((brain["inbox_pending"] as? NSNumber)?.intValue ?? 0)
        let paused = (digest["paused"] as? Bool) ?? false
        let pausedReason = (digest["paused_reason"] as? String) ?? ""

        if !paired || bStatus != "green" {
            digestStatusLbl.stringValue = "Brain 消化进度：等待连接 Brain…"
            digestStatusLbl.textColor = .secondaryLabelColor
            digestProgressBar.doubleValue = 0
            onDigestMenuTextChanged?(nil)
        } else if paused {
            let reason = pausedReason.isEmpty ? "遇到异常" : pausedReason
            let txt = "⚠ Brain 消化已暂停（\(reason)）· 待消化 \(totRem) 批"
            digestStatusLbl.stringValue = txt
            digestStatusLbl.textColor = .systemRed
            digestProgressBar.doubleValue = bsInit > 0 ? (Double(bsDig) * 100.0 / Double(bsInit)) : 0
            onDigestMenuTextChanged?(txt)
        } else if bsRem > 0 {
            let pct = bsInit > 0 ? min(99.0, Double(bsDig) * 100.0 / Double(bsInit)) : 20.0
            let rtTag = rtRem > 0 ? " · 实时插队 \(rtRem) 批" : ""
            let txt = bsInit > 0
                ? "↻ Brain 消化中：历史 \(bsDig)/\(bsInit)（剩 \(bsRem) 批）\(rtTag)"
                : "↻ Brain 消化中：历史剩 \(bsRem) 批\(rtTag)"
            digestStatusLbl.stringValue = txt
            digestStatusLbl.textColor = .systemBlue
            digestProgressBar.doubleValue = pct
            onDigestMenuTextChanged?(txt)
        } else if rtRem > 0 || totRem > 0 {
            let txt = "↻ Brain 正在消化 \(max(rtRem, totRem)) 批实时新消息…"
            digestStatusLbl.stringValue = txt
            digestStatusLbl.textColor = .systemBlue
            digestProgressBar.doubleValue = 65.0
            onDigestMenuTextChanged?(txt)
        } else {
            let wakeTag = lastWake.isEmpty ? "" : " · 最近处理 \(lastWake)"
            digestStatusLbl.stringValue = "✓ Brain 已全部消化完成（待消化 0 批\(wakeTag)）"
            digestStatusLbl.textColor = .systemGreen
            digestProgressBar.doubleValue = 100.0
            onDigestMenuTextChanged?(nil)
        }

        // 2. Per-Source Status + Cumulative Imported Totals
        let wx = (checks["wechat"] as? [String: Any]) ?? [:]
        let wxEnabled = (wx["enabled"] as? Bool) ?? false
        let wxReady = (wx["ready"] as? Bool) ?? false
        let wxReason = (wx["reason"] as? String) ?? ""
        let wxStats = sourceStats("wechat", exact: true)
        if !wxEnabled {
            wechatSourceDot.textColor = .systemGray
            wechatSourceLbl.stringValue = "微信 4.x 只读：未开启 · 累计导入 \(wxStats.items) 条消息（\(wxStats.batches) 批）"
        } else if wxReady {
            wechatSourceDot.textColor = .systemGreen
            wechatSourceLbl.stringValue = "微信 4.x 只读：已就绪 · 累计导入 \(wxStats.items) 条消息（\(wxStats.batches) 批）"
        } else {
            wechatSourceDot.textColor = .systemOrange
            wechatSourceLbl.stringValue = "微信 4.x 只读：未就绪（\(wxReason)）· 已导入 \(wxStats.items) 条"
        }

        let al = (checks["agent_logs"] as? [String: Any]) ?? [:]
        let alEnabled = (al["enabled"] as? Bool) ?? true
        let alTotal = (al["total_sessions"] as? NSNumber)?.intValue ?? 0
        let alDet = (al["detected_sessions"] as? [String: Any]) ?? [:]
        let agCnt = (alDet["antigravity"] as? NSNumber)?.intValue ?? 0
        let cxCnt = (alDet["codex"] as? NSNumber)?.intValue ?? 0
        let ccCnt = (alDet["claude_code"] as? NSNumber)?.intValue ?? 0
        let agStats = sourceStats("agent:")
        agentsSourceDot.textColor = alEnabled ? (alTotal > 0 ? .systemGreen : .systemOrange) : .systemGray
        agentsSourceLbl.stringValue = "桌面 Agent：发现 \(alTotal) 个会话（AGY \(agCnt) / Codex \(cxCnt) / Claude \(ccCnt)）· 累计导入 \(agStats.items) 段"

        let gd = (checks["git_docs"] as? [String: Any]) ?? [:]
        let gdEnabled = (gd["enabled"] as? Bool) ?? true
        let gdRepos = (gd["watched_repos"] as? NSNumber)?.intValue ?? 0
        let gitStats = sourceStats("git:")
        gitSourceDot.textColor = gdEnabled ? (gdRepos > 0 ? .systemGreen : .systemGray) : .systemGray
        gitSourceLbl.stringValue = "Git 白名单：监控 \(gdRepos) 个仓库 · 累计导入 \(gitStats.items) 条摘要"

        let queue = (checks["queue"] as? [String: Any]) ?? [:]
        let qStatus = (queue["status"] as? String) ?? "green"
        let pending = (queue["pending"] as? NSNumber)?.intValue ?? 0
        let dead = (queue["dead_letter"] as? NSNumber)?.intValue ?? 0
        let drafts = (queue["active_drafts"] as? NSNumber)?.intValue ?? 0
        let lastSync = shortIsoTime((queue["last_successful_sync_at"] as? String) ?? "")
        let totalItems = (imports["total_items"] as? NSNumber)?.intValue ?? 0
        let totalBatches = (imports["total_batches"] as? NSNumber)?.intValue ?? 0
        queueSourceDot.textColor = qStatus == "green" ? .systemGreen : (qStatus == "yellow" ? .systemOrange : .systemRed)
        let syncNote = lastSync.isEmpty ? "" : " · 最近同步 \(lastSync)"
        let syncState = (doctor["sync_state"] as? [String: Any]) ?? [:]
        let initDone = (syncState["initial_sync_completed"] as? Bool) ?? false
        let newSources = (syncState["new_sources_pending_init"] as? [String]) ?? []
        let scheduleTag = initDone ? "" : " · 待首次同步（完成后再开启定时增量）"
        queueSourceLbl.stringValue = "队列与账本：待传 \(pending) · 死信 \(dead) · 活跃草稿 \(drafts) · 累计上传 \(totalItems) 条（\(totalBatches) 批）\(syncNote)\(scheduleTag)"

        // 3. Sync State -> Primary button semantics (Initial Sync vs Incremental Sync + New Source Backfill)
        initialSyncCompleted = initDone
        if initDone {
            primarySyncBtn.title = "立即增量同步"
            backfillNewBtn.isHidden = newSources.isEmpty
            historyRangePopup.isHidden = newSources.isEmpty
            if !newSources.isEmpty {
                backfillNewBtn.title = "补齐新源 (\(newSources.count))"
            }
        } else {
            primarySyncBtn.title = "开始首次同步"
            historyRangePopup.isHidden = false
            backfillNewBtn.isHidden = true
        }

        // 4. Recent Imported Items Table
        if let rec = imports["recent"] as? [[String: Any]] {
            recentImports = rec
            recentTable.reloadData()
        }

        // 4. Config checkboxes & project rules
        if let cfg = data["config"] as? [String: Any] {
            if let devName = cfg["device_name"] as? String, !devName.isEmpty {
                deviceNameField.stringValue = devName
            }
            agentLogsCheck.state = ((cfg["enable_agent_logs"] as? Bool) ?? true) ? .on : .off
            gitDocsCheck.state = ((cfg["enable_git_docs"] as? Bool) ?? true) ? .on : .off
            wechatCheck.state = ((cfg["enable_wechat"] as? Bool) ?? true) ? .on : .off
            notifyCheck.state = ((cfg["enable_notifications"] as? Bool) ?? true) ? .on : .off
            let curInt = (cfg["sync_interval_seconds"] as? NSNumber)?.intValue ?? 600
            if let matchIdx = syncIntervalOptions.firstIndex(where: { $0.seconds == curInt }) {
                syncIntervalPopup.selectItem(at: matchIdx)
            } else {
                syncIntervalPopup.selectItem(at: 1)
            }
            if let rules = cfg["project_rules"] as? [[String: Any]] {
                projectRules = rules
                projectTable.reloadData()
            }
        }
    }

    private func renderBrainOverview() {
        guard let data = cachedOverview else { return }
        let sections = (data["sections"] as? [String: Any]) ?? [:]
        let topics = (data["topics"] as? [String]) ?? []
        let runs = (data["recent_runs"] as? [[String: Any]]) ?? []
        let policies = (data["chat_policies"] as? [[String: Any]]) ?? []
        let tok = (data["token_usage"] as? [String: Any]) ?? [:]
        let todayTok = ((tok["today"] as? [String: Any])?["total_tokens"] as? NSNumber)?.intValue ?? 0
        let totalTok = ((tok["total"] as? [String: Any])?["total_tokens"] as? NSNumber)?.intValue ?? 0

        brainMetaLbl.textColor = .secondaryLabelColor
        brainMetaLbl.stringValue = "冷专题：\(topics.count) 个 · 群聊策略：\(policies.count) 个 · 最近消化记录：\(runs.count) 轮 · Token 今日 \(todayTok) / 累计 \(totalTok)"

        switch brainSegment.selectedSegment {
        case 0:
            let txt = ((sections["threads"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            brainContentView.string = txt.isEmpty
                ? "Brain 还没有提炼出当前活线程（threads.md 为空）。\n等待本机导入内容并完成一轮后台消化后，这里会直接显示它认为你正在推进的核心事项。"
                : txt
        case 1:
            let rec = ((sections["recent"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            var out = rec.isEmpty ? "Brain 还没有写入最近动态（memory/recent.md 为空）。" : rec
            if !topics.isEmpty {
                out += "\n\n────────────────────────\n已沉淀冷专题（memory/topics/）：\n• " + topics.joined(separator: "\n• ")
            }
            brainContentView.string = out
        case 2:
            if runs.isEmpty {
                brainContentView.string = "暂无大脑后台消化记录（telemetry/runs.jsonl 为空）。"
            } else {
                var blocks: [String] = []
                for r in runs {
                    let ts = shortIsoTime((r["timestamp"] as? String) ?? "")
                    let trig = (r["trigger"] as? String) ?? "wake"
                    let durMs = (r["duration_ms"] as? NSNumber)?.intValue ?? 0
                    let tokens = (r["total_tokens"] as? NSNumber)?.intValue ?? 0
                    let files = (r["files_modified"] as? [String]) ?? []
                    let summary = ((r["summary"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    let filesStr = files.isEmpty ? "无文件修改" : "修改：\(files.joined(separator: ", "))"
                    var block = "【\(ts)】\(trig) · \(String(format: "%.1f", Double(durMs) / 1000.0))s · \(tokens) tok · \(filesStr)"
                    if !summary.isEmpty {
                        block += "\n\(summary)"
                    }
                    blocks.append(block)
                }
                brainContentView.string = blocks.joined(separator: "\n\n────────────────────────\n\n")
            }
        case 3:
            if policies.isEmpty {
                brainContentView.string = "Brain 尚未为任何群聊定档（未定档群默认先抽样探路，再由模型自动定档）。"
            } else {
                let groups: [(String, String)] = [
                    ("full", "【全量关注 · full】（全部消息进入大脑消化）"),
                    ("mentions_only", "【仅看提及/发言 · mentions_only】（被 @、被回复或你发言时进入消化，其余无损归档）"),
                    ("archive_only", "【仅归档 · archive_only】（0 Token 仅归档，但一旦你在该群发言会自动重激活）"),
                ]
                var parts: [String] = []
                for (code, header) in groups {
                    let matched = policies.filter { (($0["policy"] as? String) ?? "") == code }
                    if matched.isEmpty { continue }
                    var sec = "\(header)（\(matched.count) 个）"
                    for p in matched {
                        let ch = ((p["channel"] as? String) == "feishu") ? "飞书" : "微信"
                        let name = (p["chat_name"] as? String) ?? ""
                        let reason = (p["reason"] as? String) ?? ""
                        sec += "\n  • [\(ch)] \(name)" + (reason.isEmpty ? "" : " — \(reason)")
                    }
                    parts.append(sec)
                }
                brainContentView.string = parts.joined(separator: "\n\n")
            }
        default:
            break
        }
        brainContentView.scrollToBeginningOfDocument(nil)
    }

    private func setBusy(_ busy: Bool, message: String? = nil) {
        if busy {
            footerSpinner.startAnimation(nil)
        } else {
            footerSpinner.stopAnimation(nil)
        }
        if let msg = message {
            setFooter(msg)
        }
    }

    private func setFooter(_ message: String, isError: Bool = false) {
        footerStatusLabel.stringValue = message
        footerStatusLabel.textColor = isError ? .systemRed : .secondaryLabelColor
    }

    // MARK: NSTableViewDataSource / Delegate

    func numberOfRows(in tableView: NSTableView) -> Int {
        if tableView === recentTable {
            return recentImports.count
        }
        return projectRules.count
    }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        let colId = tableColumn?.identifier.rawValue ?? ""
        if tableView === recentTable {
            guard row >= 0 && row < recentImports.count else { return nil }
            let item = recentImports[row]
            let text: String
            switch colId {
            case "sent_at": text = shortIsoTime((item["sent_at"] as? String) ?? "")
            case "source": text = friendlySourceName((item["source"] as? String) ?? "")
            case "title": text = (item["title"] as? String) ?? ""
            case "count": text = "\((item["item_count"] as? NSNumber)?.intValue ?? 0)"
            case "route": text = friendlyRoutingMode((item["routing_mode"] as? String) ?? "")
            default: text = ""
            }
            let cellId = NSUserInterfaceItemIdentifier("recent_\(colId)")
            let cell = (tableView.makeView(withIdentifier: cellId, owner: self) as? NSTextField) ?? makeLabel("", size: 11.5)
            cell.identifier = cellId
            cell.stringValue = text
            cell.lineBreakMode = .byTruncatingTail
            return cell
        }

        guard row >= 0 && row < projectRules.count else { return nil }
        let rule = projectRules[row]
        let text: String
        switch colId {
        case "path": text = (rule["path"] as? String) ?? ""
        case "policy": text = (rule["policy"] as? String) ?? "normal"
        case "git": text = ((rule["git_watch"] as? Bool) ?? false) ? "开启" : "关闭"
        default: text = ""
        }
        let cellId = NSUserInterfaceItemIdentifier("proj_\(colId)")
        let cell = (tableView.makeView(withIdentifier: cellId, owner: self) as? NSTextField) ?? makeLabel("", size: 12)
        cell.identifier = cellId
        cell.stringValue = text
        cell.lineBreakMode = .byTruncatingMiddle
        return cell
    }

    // MARK: User Actions

    @objc private func onRefreshClicked() {
        refreshStatus()
    }

    @objc private func onJumpBrainTabClicked() {
        showTab("brain")
    }

    @objc private func onRefreshBrainClicked() {
        refreshBrainOverview()
    }

    @objc private func onBrainSegmentChanged() {
        renderBrainOverview()
    }

    @objc private func onCorrectBrainClicked() {
        let starters = [
            "我刚看了你总结的当前活线程，想纠正一下：",
            "我刚看了你总结的最近动态，有几点需要纠正：",
            "我刚看了你的消化记录，想补充/纠正一下重点：",
            "我刚看了你的群聊关注策略，想调整一下某个群的档位：",
        ]
        let idx = max(0, min(starters.count - 1, brainSegment.selectedSegment))
        chatInputField.stringValue = starters[idx]
        showTab("chat")
        window?.makeFirstResponder(chatInputField)
    }

    @objc private func onPrimarySyncClicked() {
        if initialSyncCompleted {
            runIncrementalSync()
        } else {
            runInitialSync(onlyNew: false)
        }
    }

    @objc private func onBackfillNewSourcesClicked() {
        runInitialSync(onlyNew: true)
    }

    @objc private func onFullInitialSyncClicked() {
        runInitialSync(onlyNew: false)
    }

    private func runIncrementalSync() {
        setBusy(true, message: "正在执行全源增量同步…")
        bridge.call("sync_once", params: ["flush_agents": true]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                let fl = (data["flushed"] as? [String: Any]) ?? [:]
                let sent = (fl["sent"] as? NSNumber)?.intValue ?? 0
                let q = (fl["queue"] as? [String: Any]) ?? [:]
                let pending = (q["pending"] as? NSNumber)?.intValue ?? 0
                self.setFooter("增量同步完成：本次上传 \(sent) 批，剩余待传 \(pending) 批")
                self.refreshStatus()
            case .failure(let err):
                self.setFooter("增量同步失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onOverviewRangeChanged() {
        let idx = historyRangePopup.indexOfSelectedItem
        if idx >= 0 && idx < historyRangeOptions.count {
            settingsHistoryPopup.selectItem(at: idx)
        }
    }

    @objc private func onSettingsRangeChanged() {
        let idx = settingsHistoryPopup.indexOfSelectedItem
        if idx >= 0 && idx < historyRangeOptions.count {
            historyRangePopup.selectItem(at: idx)
        }
    }

    private func selectedHistoryRange() -> (title: String, days: Int) {
        let idx = historyRangePopup.indexOfSelectedItem
        if idx >= 0 && idx < historyRangeOptions.count {
            return historyRangeOptions[idx]
        }
        return ("近 30 天", 30)
    }

    private func runInitialSync(onlyNew: Bool) {
        let range = selectedHistoryRange()
        let label = onlyNew ? "补齐新接入信息源（\(range.title)）" : "首次初始化同步（\(range.title)）"
        setBusy(true, message: "正在执行\(label)…")
        primarySyncBtn.isEnabled = false
        backfillNewBtn.isEnabled = false
        let gitCommits = range.days == 0 ? -1 : 20
        bridge.call("initial_sync", params: ["days": range.days, "git_commits": gitCommits, "only_new_sources": onlyNew]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            self.primarySyncBtn.isEnabled = true
            self.backfillNewBtn.isEnabled = true
            switch res {
            case .success(let data):
                let fl = (data["flushed"] as? [String: Any]) ?? [:]
                let sent = (fl["sent"] as? NSNumber)?.intValue ?? 0
                let authErr = (fl["auth_error"] as? String) ?? ""
                if !authErr.isEmpty {
                    self.setFooter("\(label)中断：\(authErr)", isError: true)
                } else {
                    self.setFooter("\(label)完成：共上传 \(sent) 批到 Brain，后续将自动增量同步")
                }
                self.refreshStatus()
            case .failure(let err):
                self.setFooter("\(label)失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onCopyDiagClicked() {
        bridge.call("diagnostics") { [weak self] res in
            guard let self else { return }
            switch res {
            case .success(let data):
                let text = (data["text"] as? String) ?? ""
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(text, forType: .string)
                self.setFooter("已复制脱敏诊断报告到剪贴板")
            case .failure(let err):
                self.setFooter("生成诊断报告失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onCopyMCPClicked() {
        let appSrc = "/Applications/Better Me Edge.app/Contents/Resources/edge_src"
        let snippet = """
        {
          "mcpServers": {
            "better-me": {
              "command": "python3",
              "args": ["-m", "better_me_edge.cli", "mcp"],
              "env": {
                "PYTHONPATH": "\(appSrc)"
              }
            }
          }
        }
        """
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(snippet, forType: .string)
        setFooter("已复制 macOS 只读 MCP 配置片段到剪贴板")
    }

    @objc private func onCheckUpdateClicked() {
        setBusy(true, message: "正在检查新版本…")
        hotUpdateBtn.isHidden = true
        bridge.call("check_update", params: ["force_refresh": true]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                let hasUpd = (data["has_update"] as? Bool) ?? false
                let latest = (data["latest_version"] as? String) ?? ""
                let current = (data["current_version"] as? String) ?? ""
                let src = ((data["source"] as? String) == "brain_proxy") ? "Brain 代理" : "GitHub"
                let canHot = (data["can_hot_update"] as? Bool) ?? false
                if hasUpd {
                    self.updateStatusLbl.stringValue = "发现新版本 v\(latest)（当前 v\(current) · 来源：\(src)）"
                    self.updateStatusLbl.textColor = .systemBlue
                    self.hotUpdateBtn.isHidden = !canHot
                    self.setFooter("发现新版本 v\(latest)")
                } else {
                    self.updateStatusLbl.stringValue = "已是最新版本（v\(current) · 来源：\(src)）"
                    self.updateStatusLbl.textColor = .systemGreen
                    self.setFooter("已是最新版本")
                }
            case .failure(let err):
                self.updateStatusLbl.stringValue = "检查更新失败：\(err.localizedDescription)"
                self.updateStatusLbl.textColor = .systemRed
                self.setFooter("检查更新失败", isError: true)
            }
        }
    }

    @objc private func onApplyUpdateClicked() {
        setBusy(true, message: "正在下载并校验 SHA-256 热更新包…")
        hotUpdateBtn.isEnabled = false
        bridge.call("apply_update", params: ["force_refresh": true]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            self.hotUpdateBtn.isEnabled = true
            switch res {
            case .success(let data):
                let updated = (data["updated"] as? Bool) ?? false
                let ver = (data["version"] as? String) ?? ""
                if updated {
                    self.pendingHotUpdateVersion = ver
                    self.hotUpdateBtn.isHidden = true
                    self.updateStatusLbl.stringValue = "已下载 v\(ver)，正在原地重启后台引擎（macOS 权限与配置全部保留）…"
                    self.updateStatusLbl.textColor = .systemBlue
                    self.setFooter("已安装 v\(ver)，正在原地重启后台引擎…")
                } else {
                    self.setFooter("已是最新版本")
                }
            case .failure(let err):
                self.setFooter("热更新失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onPastePairUriClicked() {
        if let str = NSPasteboard.general.string(forType: .string)?.trimmingCharacters(in: .whitespacesAndNewlines),
           !str.isEmpty {
            pairUriField.stringValue = str
            pairResultLbl.stringValue = "已填入剪贴板内容，点击「一键配对」即可。"
            pairResultLbl.textColor = .secondaryLabelColor
        } else {
            pairResultLbl.stringValue = "剪贴板中没有文本内容"
            pairResultLbl.textColor = .systemOrange
        }
    }

    @objc private func onPairClicked() {
        let uri = pairUriField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !uri.isEmpty else {
            pairResultLbl.stringValue = "请先粘贴来自 Brain Setup 页的 bm://pair?... 配对串"
            pairResultLbl.textColor = .systemRed
            return
        }
        let devName = deviceNameField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        setBusy(true, message: "正在与 Brain 配对…")
        bridge.call("pair", params: ["uri": uri, "device_name": devName]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                let devId = (data["device_id"] as? String) ?? ""
                self.pairUriField.stringValue = ""
                self.pairResultLbl.stringValue = "配对成功！device_id = \(devId)"
                self.pairResultLbl.textColor = .systemGreen
                self.setFooter("配对成功，已自动建立实时推送连接")
                self.refreshStatus()
                self.showTab("overview")
            case .failure(let err):
                self.pairResultLbl.stringValue = "配对失败：\(err.localizedDescription)"
                self.pairResultLbl.textColor = .systemRed
                self.setFooter("配对失败", isError: true)
            }
        }
    }

    @objc private func onUnpairClicked() {
        let alert = NSAlert()
        alert.messageText = "确认解除与当前 Brain 的配对？"
        alert.informativeText = "解除后本机将暂停同步与推送，直到你重新粘贴新的配对串。"
        alert.addButton(withTitle: "解除配对")
        alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        bridge.call("unpair") { [weak self] _ in
            self?.setFooter("已解除配对")
            self?.refreshStatus()
        }
    }

    @objc private func onSettingsToggled() {
        if isUpdatingUI { return }
        let idx = syncIntervalPopup.indexOfSelectedItem
        let syncSec = (idx >= 0 && idx < syncIntervalOptions.count) ? syncIntervalOptions[idx].seconds : 600
        let params: [String: Any] = [
            "enable_agent_logs": agentLogsCheck.state == .on,
            "enable_git_docs": gitDocsCheck.state == .on,
            "enable_wechat": wechatCheck.state == .on,
            "enable_notifications": notifyCheck.state == .on,
            "sync_interval_seconds": syncSec,
        ]
        bridge.call("update_settings", params: params) { [weak self] res in
            guard let self else { return }
            switch res {
            case .success:
                self.setFooter("采集与通知偏好已自动保存")
                self.refreshStatus()
            case .failure(let err):
                self.setFooter("保存设置失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onSetupWechatClicked() {
        let guide = NSAlert()
        guide.messageText = "一键配置微信 4.x 只读采集"
        guide.informativeText = """
        仅首次配置需要完成以下步骤（全程严格只读，绝不代发消息）：

        1. 确认已在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」勾选 Better Me Edge（首次勾选后需重启本应用）；
        2. 请先完全退出当前正在运行的微信（⌘Q），避免登录窗口冲突；
        3. 点击「开始配置」后将自动安装同步组件并弹出一个临时微信登录窗口，请在里面用手机扫码/确认登录一次；
        4. 获取只读密钥后临时窗口会自动关闭，之后即可正常重新打开微信使用。
        """
        guide.addButton(withTitle: "开始配置")
        guide.addButton(withTitle: "去授磁盘权限…")
        guide.addButton(withTitle: "取消")
        let choice = guide.runModal()
        if choice == .alertSecondButtonReturn {
            onOpenFDAClicked()
            return
        }
        guard choice == .alertFirstButtonReturn else { return }

        setBusy(true, message: "正在一键配置微信（如弹出临时微信窗口，请扫码/确认登录一次）…")
        bridge.call("wechat_setup", params: ["timeout_seconds": 180]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                let ok = (data["ok"] as? Bool) ?? false
                if ok {
                    self.setFooter("✓ 微信 4.x 只读采集配置完成并已就绪！")
                } else {
                    let err = (data["error"] as? String) ?? "配置未完成"
                    self.setFooter("微信配置未完成：\(err)", isError: true)
                    let alert = NSAlert()
                    alert.messageText = "微信配置提示"
                    alert.informativeText = err
                    alert.runModal()
                }
                self.refreshStatus()
            case .failure(let err):
                self.setFooter("微信配置失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onOpenFDAClicked() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func onPickFolderClicked() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "选择项目目录"
        if panel.runModal() == .OK, let url = panel.url {
            projectPathField.stringValue = url.path
        }
    }

    @objc private func onSaveProjectRuleClicked() {
        let path = projectPathField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !path.isEmpty else {
            setFooter("请先输入或选择一个项目目录", isError: true)
            return
        }
        let policy = projectPolicyPopup.selectedItem?.title ?? "normal"
        let gitWatch = projectGitCheck.state == .on
        bridge.call("project_upsert", params: ["path": path, "policy": policy, "git_watch": gitWatch]) { [weak self] res in
            guard let self else { return }
            switch res {
            case .success(let data):
                if let rules = data["project_rules"] as? [[String: Any]] {
                    self.projectRules = rules
                    self.projectTable.reloadData()
                }
                self.projectPathField.stringValue = ""
                self.setFooter("已保存项目隐私规则")
            case .failure(let err):
                self.setFooter("保存项目规则失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onRemoveProjectRuleClicked() {
        let row = projectTable.selectedRow
        guard row >= 0 && row < projectRules.count,
              let path = projectRules[row]["path"] as? String else {
            setFooter("请先在列表中选中一条项目规则", isError: true)
            return
        }
        bridge.call("project_remove", params: ["path": path]) { [weak self] res in
            guard let self else { return }
            switch res {
            case .success(let data):
                if let rules = data["project_rules"] as? [[String: Any]] {
                    self.projectRules = rules
                    self.projectTable.reloadData()
                }
                self.setFooter("已移除项目规则")
            case .failure(let err):
                self.setFooter("移除失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    @objc private func onSendChatClicked() {
        let text = chatInputField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        chatInputField.stringValue = ""
        appendChatLine("【我】\(text)")
        chatSendBtn.isEnabled = false
        setBusy(true, message: "Brain 正在思考…")
        bridge.call("chat", params: ["text": text, "session_hint": "edge_macos"]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            self.chatSendBtn.isEnabled = true
            switch res {
            case .success(let data):
                let reply = (data["reply"] as? String) ?? "（空回复）"
                self.appendChatLine("【Better Me】\(reply)")
                self.setFooter("已收到 Brain 回复")
                if let consumed = data["consumed_pocket_ids"] as? [Any], !consumed.isEmpty {
                    self.updatePocketCount(0)
                }
            case .failure(let err):
                self.appendChatLine("【错误】\(err.localizedDescription)")
                self.setFooter("对话失败：\(err.localizedDescription)", isError: true)
            }
        }
    }

    private func appendChatLine(_ text: String) {
        let prefix = chatTextView.string.isEmpty ? "" : "\n"
        chatTextView.string += "\(prefix)\(text)\n"
        chatTextView.scrollToEndOfDocument(nil)
    }

    @objc private func onClearLogsClicked() {
        logLines.removeAll()
        logTextView.string = ""
    }
}

// MARK: - App Delegate

final class EdgeAppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private let statusMenuItem = NSMenuItem(title: "状态：正在启动…", action: nil, keyEquivalent: "")
    private let digestMenuItem = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private var signalSources: [DispatchSourceSignal] = []

    private let bridge = EdgeIPCBridge()
    private let toast = EdgeToastPresenter()
    private lazy var mainWindow = EdgeMainWindowController(bridge: bridge)
    private var pendingPairingURI: String?
    private var restartWatchdog: DispatchWorkItem?

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let bundleId = Bundle.main.bundleIdentifier {
            let me = ProcessInfo.processInfo.processIdentifier
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)
                .filter { $0.processIdentifier != me }
            if !others.isEmpty {
                others.first?.activate(options: .activateIgnoringOtherApps)
                NSApp.terminate(nil)
                return
            }
        }

        installSignalHandlers()
        setupMainMenu()
        setupStatusBar()
        wireBridgeAndToast()
        bridge.start()
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu(title: "Better Me Edge")
        appMenu.addItem(withTitle: "打开接入与进度…", action: #selector(openOverview), keyEquivalent: "o")
        appMenu.addItem(withTitle: "查看大脑总结…", action: #selector(openBrainSummary), keyEquivalent: "b")
        appMenu.addItem(withTitle: "快捷对话…", action: #selector(openQuickChat), keyEquivalent: "k")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "关闭当前窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        appMenu.addItem(withTitle: "退出 Better Me Edge", action: #selector(quitApp), keyEquivalent: "q")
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

    func application(_ application: NSApplication, open urls: [URL]) {
        for url in urls where url.scheme?.lowercased() == "bm" {
            pendingPairingURI = url.absoluteString
            mainWindow.fillPairingURI(url.absoluteString)
            break
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        bridge.stop()
    }

    private func installSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        for sig in [SIGTERM, SIGINT] {
            let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            src.setEventHandler { [weak self] in
                self?.bridge.stop()
                NSApp.terminate(nil)
            }
            src.resume()
            signalSources.append(src)
        }
    }

    private func setupStatusBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            btn.image = NSImage(systemSymbolName: "brain.head.profile", accessibilityDescription: "Better Me Edge")
            btn.imagePosition = .imageLeading
        }

        let menu = NSMenu()
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)
        digestMenuItem.isEnabled = false
        digestMenuItem.isHidden = true
        menu.addItem(digestMenuItem)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "打开接入与进度…", action: #selector(openOverview), keyEquivalent: "o"))
        menu.addItem(NSMenuItem(title: "查看大脑总结…", action: #selector(openBrainSummary), keyEquivalent: "b"))
        menu.addItem(NSMenuItem(title: "快捷对话…", action: #selector(openQuickChat), keyEquivalent: "k"))
        menu.addItem(NSMenuItem(title: "立即增量同步", action: #selector(triggerSync), keyEquivalent: "s"))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "授予完全磁盘访问权限（微信）…", action: #selector(openFullDiskAccess), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "检查更新…", action: #selector(openUpdateCheck), keyEquivalent: ""))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "重启后台采集引擎", action: #selector(restartEngine), keyEquivalent: "r"))
        menu.addItem(NSMenuItem(title: "退出 Better Me Edge", action: #selector(quitApp), keyEquivalent: "q"))
        statusItem.menu = menu
    }

    private func wireBridgeAndToast() {
        mainWindow.onDigestMenuTextChanged = { [weak self] text in
            guard let self else { return }
            if let t = text, !t.isEmpty {
                self.digestMenuItem.title = t
                self.digestMenuItem.isHidden = false
            } else {
                self.digestMenuItem.isHidden = true
            }
        }

        toast.onOpenChat = { [weak self] in
            self?.mainWindow.showTab("chat")
        }
        toast.onFeedbackAction = { [weak self] itemId, action in
            self?.bridge.call("feedback", params: ["item_id": itemId, "action": action]) { res in
                if case .failure(let err) = res {
                    self?.mainWindow.appendLog("[\(nowTimeLabel())] 反馈提交失败：\(err.localizedDescription)")
                }
            }
        }

        bridge.onLog = { [weak self] line in
            self?.mainWindow.appendLog(line)
        }

        bridge.onReady = { [weak self] info in
            guard let self else { return }
            self.restartWatchdog?.cancel()
            self.restartWatchdog = nil
            let paired = (info["paired"] as? Bool) ?? false
            let ver = (info["edge_version"] as? String) ?? ""
            self.statusMenuItem.title = paired ? "● 已连接 Brain (v\(ver))" : "○ 尚未配对 Brain (v\(ver))"
            self.mainWindow.notifyEngineReady(version: ver)
            self.mainWindow.refreshStatus()
            if let uri = self.pendingPairingURI {
                self.pendingPairingURI = nil
                self.mainWindow.fillPairingURI(uri)
            } else if !paired {
                self.mainWindow.showTab("settings")
            }
        }

        bridge.onEvent = { [weak self] ename, data in
            guard let self else { return }
            switch ename {
            case "restart_requested":
                self.restartWatchdog?.cancel()
                let wd = DispatchWorkItem { [weak self] in
                    self?.mainWindow.appendLog("[\(nowTimeLabel())] 原地重启超时，强制重启后台采集引擎以加载新版本…")
                    self?.bridge.start()
                }
                self.restartWatchdog = wd
                DispatchQueue.main.asyncAfter(deadline: .now() + 4.0, execute: wd)
            case "progress":
                self.mainWindow.updateLiveProgress(data)
            case "outbox_push":
                let itemId = (data["item_id"] as? String) ?? ""
                let title = (data["title"] as? String) ?? "Better Me 提醒"
                let body = (data["body"] as? String) ?? ""
                let actions = (data["actions"] as? [String]) ?? ["accept", "defer", "dismiss"]
                self.toast.show(itemId: itemId, title: title, body: body, actions: actions)
            case "outbox_resolved":
                let itemId = (data["item_id"] as? String) ?? ""
                self.toast.dismissIfMatching(itemId: itemId)
            case "pocket_update":
                let cnt = (data["on_next_chat_count"] as? NSNumber)?.intValue ?? 0
                self.statusItem.button?.title = cnt > 0 ? " \(cnt)" : ""
                self.mainWindow.updatePocketCount(cnt)
            case "auth_error":
                let msg = (data["message"] as? String) ?? "设备 Token 已失效"
                self.statusMenuItem.title = "⚠ 连接失效：请重新配对"
                self.toast.show(itemId: "", title: "Brain 连接已失效", body: msg, actions: [])
            case "sync_complete":
                self.mainWindow.refreshStatus()
            default:
                break
            }
        }
    }

    @objc private func openOverview() {
        mainWindow.refreshStatus()
        mainWindow.showTab("overview")
    }

    @objc private func openBrainSummary() {
        mainWindow.showTab("brain")
    }

    @objc private func openQuickChat() {
        mainWindow.showTab("chat")
    }

    @objc private func triggerSync() {
        bridge.call("sync_once", params: ["flush_agents": true]) { [weak self] _ in
            self?.mainWindow.refreshStatus()
        }
    }

    @objc private func openFullDiskAccess() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openUpdateCheck() {
        mainWindow.showTab("overview")
    }

    @objc private func restartEngine() {
        bridge.start()
    }

    @objc private func quitApp() {
        bridge.stop()
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = EdgeAppDelegate()
app.delegate = delegate
app.run()
