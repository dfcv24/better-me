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

// MARK: - Native Tabbed Edge Companion Window (Zero WebView / Zero Browser)

final class EdgeMainWindowController: NSWindowController, NSTableViewDataSource, NSTableViewDelegate, NSWindowDelegate {
    private let bridge: EdgeIPCBridge

    private let tabView = NSTabView()
    private let headerVersionLabel = makeLabel("v…", size: 11, weight: .medium, color: .secondaryLabelColor)
    private let footerStatusLabel = makeLabel("就绪", size: 12, color: .secondaryLabelColor)
    private let footerSpinner = NSProgressIndicator()

    // Tab 1: Overview & Pairing
    private let brainDot = NSTextField(labelWithString: "●")
    private let brainStatusLbl = makeLabel("正在检测 Brain 连接…", size: 12)
    private let queueDot = NSTextField(labelWithString: "●")
    private let queueStatusLbl = makeLabel("本地队列：--", size: 12)
    private let agentsStatusLbl = makeLabel("桌面 Agent：--", size: 12, color: .secondaryLabelColor)
    private let wechatStatusLbl = makeLabel("微信 4.x 只读：--", size: 12, color: .secondaryLabelColor)
    private let updateStatusLbl = makeLabel("", size: 12, color: .secondaryLabelColor)
    private let hotUpdateBtn = NSButton(title: "一键热更新并重启", target: nil, action: nil)

    private let pairUriField = NSTextField()
    private let deviceNameField = NSTextField()
    private let pairResultLbl = makeLabel("", size: 12, color: .secondaryLabelColor)
    private let unpairBtn = NSButton(title: "解除配对", target: nil, action: nil)

    // Tab 2: Collectors & Project Privacy
    private let agentLogsCheck = NSButton(checkboxWithTitle: "采集桌面 Agent 会话（Antigravity / Codex / Claude Code，自动降噪脱敏）", target: nil, action: nil)
    private let gitDocsCheck = NSButton(checkboxWithTitle: "采集白名单仓库 Git Commit 摘要与关键文档变更（绝不上传源码）", target: nil, action: nil)
    private let wechatCheck = NSButton(checkboxWithTitle: "启用微信 4.x 本地只读采集（需授予 macOS 完全磁盘访问权限）", target: nil, action: nil)
    private let notifyCheck = NSButton(checkboxWithTitle: "接收 Brain 实时推送（原生毛玻璃交互通知）", target: nil, action: nil)

    private let projectPathField = NSTextField()
    private let projectPolicyPopup = NSPopUpButton()
    private let projectGitCheck = NSButton(checkboxWithTitle: "监控 Git 摘要", target: nil, action: nil)
    private let projectTable = NSTableView()
    private var projectRules: [[String: Any]] = []

    // Tab 3: Quick Chat
    private let pocketBannerLbl = makeLabel("", size: 12, weight: .medium, color: .systemBlue)
    private let chatTextView = NSTextView()
    private let chatInputField = NSTextField()
    private let chatSendBtn = NSButton(title: "发送", target: nil, action: nil)

    // Tab 4: Logs
    private let logTextView = NSTextView()
    private var logLines: [String] = []

    private var isUpdatingUI = false

    init(bridge: EdgeIPCBridge) {
        self.bridge = bridge
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 660, height: 570),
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
    }

    func fillPairingURI(_ uri: String) {
        pairUriField.stringValue = uri
        showTab("overview")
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

    func refreshStatus() {
        setBusy(true, message: "正在刷新状态…")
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

    private func buildUI(in win: NSWindow) {
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 660, height: 570))
        win.contentView = root

        // Header
        let badge = EdgeBadgeView(frame: NSRect(x: 20, y: 514, width: 38, height: 38))
        root.addSubview(badge)

        let titleLbl = makeLabel("Better Me Edge", size: 16, weight: .semibold)
        titleLbl.frame = NSRect(x: 68, y: 532, width: 170, height: 20)
        root.addSubview(titleLbl)

        headerVersionLabel.frame = NSRect(x: 214, y: 534, width: 120, height: 16)
        root.addSubview(headerVersionLabel)

        let subLbl = makeLabel("macOS 原生菜单栏伴侣 · 无感采集、断网缓传、原生毛玻璃推送与只读 MCP", size: 12, color: .secondaryLabelColor)
        subLbl.frame = NSRect(x: 68, y: 513, width: 560, height: 16)
        root.addSubview(subLbl)

        // Tabs
        tabView.frame = NSRect(x: 18, y: 52, width: 624, height: 452)
        root.addSubview(tabView)

        let t1 = NSTabViewItem(identifier: "overview")
        t1.label = "总览与配对"
        t1.view = buildOverviewTab()
        tabView.addTabViewItem(t1)

        let t2 = NSTabViewItem(identifier: "collectors")
        t2.label = "采集与隐私"
        t2.view = buildCollectorsTab()
        tabView.addTabViewItem(t2)

        let t3 = NSTabViewItem(identifier: "chat")
        t3.label = "快捷对话"
        t3.view = buildChatTab()
        tabView.addTabViewItem(t3)

        let t4 = NSTabViewItem(identifier: "logs")
        t4.label = "运行日志"
        t4.view = buildLogsTab()
        tabView.addTabViewItem(t4)

        // Footer
        let sep = NSBox(frame: NSRect(x: 0, y: 46, width: 660, height: 1))
        sep.boxType = .separator
        root.addSubview(sep)

        footerSpinner.style = .spinning
        footerSpinner.controlSize = .small
        footerSpinner.isDisplayedWhenStopped = false
        footerSpinner.frame = NSRect(x: 18, y: 15, width: 16, height: 16)
        root.addSubview(footerSpinner)

        footerStatusLabel.frame = NSRect(x: 40, y: 14, width: 470, height: 18)
        footerStatusLabel.lineBreakMode = .byTruncatingTail
        root.addSubview(footerStatusLabel)

        let copyMcpBtn = NSButton(title: "复制 MCP 配置", target: self, action: #selector(onCopyMCPClicked))
        copyMcpBtn.bezelStyle = .rounded
        copyMcpBtn.controlSize = .small
        copyMcpBtn.frame = NSRect(x: 526, y: 11, width: 116, height: 24)
        root.addSubview(copyMcpBtn)
    }

    // MARK: Tab 1 — Overview & Pairing

    private func buildOverviewTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 604, height: 408))

        // Health Card
        let healthCard = makeCard(frame: NSRect(x: 8, y: 204, width: 588, height: 194))
        v.addSubview(healthCard)

        let hTitle = makeLabel("红绿灯状态体检", size: 13, weight: .semibold)
        hTitle.frame = NSRect(x: 14, y: 162, width: 200, height: 18)
        healthCard.addSubview(hTitle)

        let refBtn = NSButton(title: "刷新", target: self, action: #selector(onRefreshClicked))
        refBtn.bezelStyle = .rounded
        refBtn.controlSize = .small
        refBtn.frame = NSRect(x: 516, y: 160, width: 56, height: 22)
        healthCard.addSubview(refBtn)

        brainDot.font = NSFont.systemFont(ofSize: 13)
        brainDot.textColor = .systemGray
        brainDot.frame = NSRect(x: 14, y: 134, width: 16, height: 18)
        healthCard.addSubview(brainDot)
        brainStatusLbl.frame = NSRect(x: 32, y: 134, width: 536, height: 18)
        brainStatusLbl.lineBreakMode = .byTruncatingTail
        healthCard.addSubview(brainStatusLbl)

        queueDot.font = NSFont.systemFont(ofSize: 13)
        queueDot.textColor = .systemGray
        queueDot.frame = NSRect(x: 14, y: 110, width: 16, height: 18)
        healthCard.addSubview(queueDot)
        queueStatusLbl.frame = NSRect(x: 32, y: 110, width: 536, height: 18)
        queueStatusLbl.lineBreakMode = .byTruncatingTail
        healthCard.addSubview(queueStatusLbl)

        agentsStatusLbl.frame = NSRect(x: 32, y: 86, width: 536, height: 18)
        healthCard.addSubview(agentsStatusLbl)

        wechatStatusLbl.frame = NSRect(x: 32, y: 64, width: 536, height: 18)
        healthCard.addSubview(wechatStatusLbl)

        let syncBtn = NSButton(title: "立即同步一次", target: self, action: #selector(onSyncNowClicked))
        syncBtn.bezelStyle = .rounded
        syncBtn.controlSize = .small
        syncBtn.frame = NSRect(x: 14, y: 30, width: 104, height: 24)
        healthCard.addSubview(syncBtn)

        let diagBtn = NSButton(title: "复制脱敏诊断", target: self, action: #selector(onCopyDiagClicked))
        diagBtn.bezelStyle = .rounded
        diagBtn.controlSize = .small
        diagBtn.frame = NSRect(x: 126, y: 30, width: 104, height: 24)
        healthCard.addSubview(diagBtn)

        let updBtn = NSButton(title: "检查更新", target: self, action: #selector(onCheckUpdateClicked))
        updBtn.bezelStyle = .rounded
        updBtn.controlSize = .small
        updBtn.frame = NSRect(x: 238, y: 30, width: 82, height: 24)
        healthCard.addSubview(updBtn)

        hotUpdateBtn.target = self
        hotUpdateBtn.action = #selector(onApplyUpdateClicked)
        hotUpdateBtn.bezelStyle = .rounded
        hotUpdateBtn.controlSize = .small
        hotUpdateBtn.isHidden = true
        hotUpdateBtn.frame = NSRect(x: 328, y: 30, width: 136, height: 24)
        healthCard.addSubview(hotUpdateBtn)

        updateStatusLbl.frame = NSRect(x: 14, y: 8, width: 558, height: 16)
        updateStatusLbl.lineBreakMode = .byTruncatingTail
        healthCard.addSubview(updateStatusLbl)

        // Pairing Card
        let pairCard = makeCard(frame: NSRect(x: 8, y: 12, width: 588, height: 180))
        v.addSubview(pairCard)

        let pTitle = makeLabel("配对 Better Me Brain", size: 13, weight: .semibold)
        pTitle.frame = NSRect(x: 14, y: 148, width: 240, height: 18)
        pairCard.addSubview(pTitle)

        let uriLbl = makeLabel("粘贴 Brain Setup 页生成的配对串（bm://pair?...）", size: 12, color: .secondaryLabelColor)
        uriLbl.frame = NSRect(x: 14, y: 124, width: 460, height: 16)
        pairCard.addSubview(uriLbl)

        pairUriField.placeholderString = "bm://pair?url=http%3A%2F%2F100.64.0.10%3A8790&code=..."
        pairUriField.frame = NSRect(x: 14, y: 96, width: 560, height: 24)
        pairCard.addSubview(pairUriField)

        let devLbl = makeLabel("本机设备名称（可选）", size: 12, color: .secondaryLabelColor)
        devLbl.frame = NSRect(x: 14, y: 72, width: 220, height: 16)
        pairCard.addSubview(devLbl)

        deviceNameField.placeholderString = Host.current().localizedName ?? "My MacBook"
        deviceNameField.frame = NSRect(x: 14, y: 44, width: 320, height: 24)
        pairCard.addSubview(deviceNameField)

        let pairBtn = NSButton(title: "一键配对", target: self, action: #selector(onPairClicked))
        pairBtn.bezelStyle = .rounded
        pairBtn.frame = NSRect(x: 346, y: 42, width: 100, height: 28)
        pairCard.addSubview(pairBtn)
        pairUriField.target = self
        pairUriField.action = #selector(onPairClicked)

        unpairBtn.target = self
        unpairBtn.action = #selector(onUnpairClicked)
        unpairBtn.bezelStyle = .rounded
        unpairBtn.frame = NSRect(x: 454, y: 42, width: 100, height: 28)
        pairCard.addSubview(unpairBtn)

        pairResultLbl.frame = NSRect(x: 14, y: 12, width: 560, height: 22)
        pairResultLbl.lineBreakMode = .byTruncatingTail
        pairCard.addSubview(pairResultLbl)

        return v
    }

    // MARK: Tab 2 — Collectors & Project Privacy

    private func buildCollectorsTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 604, height: 408))

        let colCard = makeCard(frame: NSRect(x: 8, y: 240, width: 588, height: 158))
        v.addSubview(colCard)

        let cTitle = makeLabel("本机采集源与通知开关（更改自动保存）", size: 13, weight: .semibold)
        cTitle.frame = NSRect(x: 14, y: 128, width: 340, height: 18)
        colCard.addSubview(cTitle)

        agentLogsCheck.target = self
        agentLogsCheck.action = #selector(onSettingsToggled)
        agentLogsCheck.frame = NSRect(x: 14, y: 102, width: 556, height: 18)
        colCard.addSubview(agentLogsCheck)

        gitDocsCheck.target = self
        gitDocsCheck.action = #selector(onSettingsToggled)
        gitDocsCheck.frame = NSRect(x: 14, y: 78, width: 556, height: 18)
        colCard.addSubview(gitDocsCheck)

        wechatCheck.target = self
        wechatCheck.action = #selector(onSettingsToggled)
        wechatCheck.frame = NSRect(x: 14, y: 54, width: 556, height: 18)
        colCard.addSubview(wechatCheck)

        notifyCheck.target = self
        notifyCheck.action = #selector(onSettingsToggled)
        notifyCheck.frame = NSRect(x: 14, y: 30, width: 320, height: 18)
        colCard.addSubview(notifyCheck)

        let fdaBtn = NSButton(title: "完全磁盘访问权限…", target: self, action: #selector(onOpenFDAClicked))
        fdaBtn.bezelStyle = .rounded
        fdaBtn.controlSize = .small
        fdaBtn.frame = NSRect(x: 332, y: 8, width: 122, height: 22)
        colCard.addSubview(fdaBtn)

        let wxBootBtn = NSButton(title: "微信历史冷启动 (30天)", target: self, action: #selector(onWechatBootstrapClicked))
        wxBootBtn.bezelStyle = .rounded
        wxBootBtn.controlSize = .small
        wxBootBtn.frame = NSRect(x: 460, y: 8, width: 118, height: 22)
        colCard.addSubview(wxBootBtn)

        // Project Privacy Card
        let projCard = makeCard(frame: NSRect(x: 8, y: 10, width: 588, height: 220))
        v.addSubview(projCard)

        let pTitle = makeLabel("项目隐私白名单与 Git 摘要监控", size: 13, weight: .semibold)
        pTitle.frame = NSRect(x: 14, y: 190, width: 320, height: 18)
        projCard.addSubview(pTitle)

        projectPathField.placeholderString = "/Users/you/code/my-project"
        projectPathField.frame = NSRect(x: 14, y: 158, width: 296, height: 24)
        projCard.addSubview(projectPathField)

        let pickBtn = NSButton(title: "选择目录…", target: self, action: #selector(onPickFolderClicked))
        pickBtn.bezelStyle = .rounded
        pickBtn.controlSize = .small
        pickBtn.frame = NSRect(x: 316, y: 159, width: 78, height: 22)
        projCard.addSubview(pickBtn)

        projectPolicyPopup.addItems(withTitles: ["normal", "local_only", "ignore"])
        projectPolicyPopup.frame = NSRect(x: 400, y: 157, width: 96, height: 24)
        projCard.addSubview(projectPolicyPopup)

        let saveRuleBtn = NSButton(title: "保存规则", target: self, action: #selector(onSaveProjectRuleClicked))
        saveRuleBtn.bezelStyle = .rounded
        saveRuleBtn.controlSize = .small
        saveRuleBtn.frame = NSRect(x: 502, y: 159, width: 72, height: 22)
        projCard.addSubview(saveRuleBtn)

        projectGitCheck.frame = NSRect(x: 14, y: 134, width: 260, height: 18)
        projCard.addSubview(projectGitCheck)

        let rmRuleBtn = NSButton(title: "删除选中", target: self, action: #selector(onRemoveProjectRuleClicked))
        rmRuleBtn.bezelStyle = .rounded
        rmRuleBtn.controlSize = .small
        rmRuleBtn.frame = NSRect(x: 502, y: 131, width: 72, height: 22)
        projCard.addSubview(rmRuleBtn)

        let scroll = NSScrollView(frame: NSRect(x: 14, y: 12, width: 560, height: 112))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        let cPath = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("path"))
        cPath.title = "本地目录"
        cPath.width = 365
        let cPol = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("policy"))
        cPol.title = "隐私策略"
        cPol.width = 95
        let cGit = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("git"))
        cGit.title = "Git 监控"
        cGit.width = 76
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

    // MARK: Tab 3 — Quick Chat

    private func buildChatTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 604, height: 408))

        pocketBannerLbl.frame = NSRect(x: 12, y: 382, width: 580, height: 18)
        pocketBannerLbl.isHidden = true
        v.addSubview(pocketBannerLbl)

        let scroll = NSScrollView(frame: NSRect(x: 10, y: 52, width: 584, height: 324))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        chatTextView.frame = NSRect(x: 0, y: 0, width: 580, height: 320)
        chatTextView.minSize = NSSize(width: 0, height: 320)
        chatTextView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        chatTextView.isVerticallyResizable = true
        chatTextView.isHorizontallyResizable = false
        chatTextView.autoresizingMask = [.width]
        chatTextView.textContainer?.containerSize = NSSize(width: 564, height: CGFloat.greatestFiniteMagnitude)
        chatTextView.textContainer?.widthTracksTextView = true
        chatTextView.isEditable = false
        chatTextView.isSelectable = true
        chatTextView.font = NSFont.systemFont(ofSize: 13)
        chatTextView.textContainerInset = NSSize(width: 8, height: 8)
        chatTextView.string = "在这里直接向你的 Better Me Brain 提问，或随手确认待办、补充背景。\n"
        scroll.documentView = chatTextView
        v.addSubview(scroll)

        chatInputField.placeholderString = "输入消息，回车发送给 Brain…"
        chatInputField.target = self
        chatInputField.action = #selector(onSendChatClicked)
        chatInputField.frame = NSRect(x: 10, y: 12, width: 492, height: 28)
        v.addSubview(chatInputField)

        chatSendBtn.target = self
        chatSendBtn.action = #selector(onSendChatClicked)
        chatSendBtn.bezelStyle = .rounded
        chatSendBtn.frame = NSRect(x: 510, y: 11, width: 84, height: 30)
        v.addSubview(chatSendBtn)

        return v
    }

    // MARK: Tab 4 — Activity Log

    private func buildLogsTab() -> NSView {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 604, height: 408))

        let scroll = NSScrollView(frame: NSRect(x: 10, y: 46, width: 584, height: 352))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder

        logTextView.frame = NSRect(x: 0, y: 0, width: 580, height: 348)
        logTextView.minSize = NSSize(width: 0, height: 348)
        logTextView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        logTextView.isVerticallyResizable = true
        logTextView.isHorizontallyResizable = false
        logTextView.autoresizingMask = [.width]
        logTextView.textContainer?.containerSize = NSSize(width: 568, height: CGFloat.greatestFiniteMagnitude)
        logTextView.textContainer?.widthTracksTextView = true
        logTextView.isEditable = false
        logTextView.isSelectable = true
        logTextView.font = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
        logTextView.textContainerInset = NSSize(width: 6, height: 6)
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
        copyBtn.frame = NSRect(x: 454, y: 12, width: 140, height: 24)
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
        if let pc = data["pocket_count"] as? Int {
            updatePocketCount(pc)
        }
        let doctor = (data["doctor"] as? [String: Any]) ?? [:]
        let checks = (doctor["checks"] as? [String: Any]) ?? [:]

        let brain = (checks["brain"] as? [String: Any]) ?? [:]
        let bStatus = (brain["status"] as? String) ?? "red"
        let paired = (brain["paired"] as? Bool) ?? false
        let latency = (brain["latency_ms"] as? NSNumber)?.doubleValue ?? 0
        let brainVer = (brain["brain_version"] as? String) ?? ""
        let bErr = (brain["error"] as? String) ?? ""

        if bStatus == "green" {
            brainDot.textColor = .systemGreen
            let verPart = brainVer.isEmpty ? "" : " · Brain v\(brainVer)"
            brainStatusLbl.stringValue = "Brain 连接：在线（\(Int(latency.rounded()))ms\(verPart)）"
        } else if paired {
            brainDot.textColor = .systemRed
            brainStatusLbl.stringValue = "Brain 连接：离线 — \(bErr)"
        } else {
            brainDot.textColor = .systemOrange
            brainStatusLbl.stringValue = "Brain 连接：尚未配对（请在下方粘贴 bm://pair 配对串）"
        }
        unpairBtn.isEnabled = paired

        let queue = (checks["queue"] as? [String: Any]) ?? [:]
        let qStatus = (queue["status"] as? String) ?? "green"
        let pending = (queue["pending"] as? Int) ?? 0
        let dead = (queue["dead_letter"] as? Int) ?? 0
        let drafts = (queue["active_drafts"] as? Int) ?? 0
        let lastSync = (queue["last_successful_sync_at"] as? String) ?? ""
        queueDot.textColor = qStatus == "green" ? .systemGreen : (qStatus == "yellow" ? .systemOrange : .systemRed)
        let syncNote = lastSync.isEmpty ? "" : " · 最近同步 \(lastSync)"
        queueStatusLbl.stringValue = "本地队列：待传 \(pending) · 死信 \(dead) · 活跃会话草稿 \(drafts)\(syncNote)"

        let al = (checks["agent_logs"] as? [String: Any]) ?? [:]
        let alTotal = (al["total_sessions"] as? NSNumber)?.intValue ?? 0
        let alDet = (al["detected_sessions"] as? [String: Any]) ?? [:]
        let agCnt = (alDet["antigravity"] as? NSNumber)?.intValue ?? 0
        let cxCnt = (alDet["codex"] as? NSNumber)?.intValue ?? 0
        let ccCnt = (alDet["claude_code"] as? NSNumber)?.intValue ?? 0
        let gd = (checks["git_docs"] as? [String: Any]) ?? [:]
        let gdRepos = (gd["watched_repos"] as? NSNumber)?.intValue ?? 0
        agentsStatusLbl.stringValue = "桌面 Agent：共 \(alTotal) 个会话（AGY \(agCnt) / Codex \(cxCnt) / Claude \(ccCnt)）· Git 白名单：\(gdRepos) 个"

        let wx = (checks["wechat"] as? [String: Any]) ?? [:]
        let wxEnabled = (wx["enabled"] as? Bool) ?? false
        let wxReady = (wx["ready"] as? Bool) ?? false
        let wxReason = (wx["reason"] as? String) ?? ""
        if !wxEnabled {
            wechatStatusLbl.stringValue = "微信 4.x 只读：未开启"
        } else if wxReady {
            wechatStatusLbl.stringValue = "微信 4.x 只读：已就绪"
        } else {
            wechatStatusLbl.stringValue = "微信 4.x 只读：未就绪（\(wxReason)）"
        }

        if let cfg = data["config"] as? [String: Any] {
            if let devName = cfg["device_name"] as? String, !devName.isEmpty {
                deviceNameField.stringValue = devName
            }
            agentLogsCheck.state = ((cfg["enable_agent_logs"] as? Bool) ?? true) ? .on : .off
            gitDocsCheck.state = ((cfg["enable_git_docs"] as? Bool) ?? true) ? .on : .off
            wechatCheck.state = ((cfg["enable_wechat"] as? Bool) ?? true) ? .on : .off
            notifyCheck.state = ((cfg["enable_notifications"] as? Bool) ?? true) ? .on : .off
            if let rules = cfg["project_rules"] as? [[String: Any]] {
                projectRules = rules
                projectTable.reloadData()
            }
        }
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
        projectRules.count
    }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        guard row >= 0 && row < projectRules.count else { return nil }
        let rule = projectRules[row]
        let colId = tableColumn?.identifier.rawValue ?? ""
        let text: String
        switch colId {
        case "path": text = (rule["path"] as? String) ?? ""
        case "policy": text = (rule["policy"] as? String) ?? "normal"
        case "git": text = ((rule["git_watch"] as? Bool) ?? false) ? "开启" : "关闭"
        default: text = ""
        }
        let cellId = NSUserInterfaceItemIdentifier("cell_\(colId)")
        let cell = (tableView.makeView(withIdentifier: cellId, owner: self) as? NSTextField)
            ?? makeLabel("", size: 12)
        cell.identifier = cellId
        cell.stringValue = text
        cell.lineBreakMode = .byTruncatingMiddle
        return cell
    }

    // MARK: User Actions

    @objc private func onRefreshClicked() {
        refreshStatus()
    }

    @objc private func onSyncNowClicked() {
        setBusy(true, message: "正在执行立即同步…")
        bridge.call("sync_once", params: ["flush_agents": true]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                let fl = (data["flushed"] as? [String: Any]) ?? [:]
                let sent = (fl["sent"] as? Int) ?? 0
                let q = (fl["queue"] as? [String: Any]) ?? [:]
                let pending = (q["pending"] as? Int) ?? 0
                self.setFooter("同步完成：本次上传 \(sent) 条，剩余待传 \(pending) 条")
                self.refreshStatus()
            case .failure(let err):
                self.setFooter("同步失败：\(err.localizedDescription)", isError: true)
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
                    self.hotUpdateBtn.isHidden = true
                    self.updateStatusLbl.stringValue = "已热更新至 v\(ver)！正在原地重启后台引擎（macOS 权限与配置全部保留）…"
                    self.updateStatusLbl.textColor = .systemGreen
                    self.setFooter("已热更新至 v\(ver)，后台引擎正在重启…")
                } else {
                    self.setFooter("已是最新版本")
                }
            case .failure(let err):
                self.setFooter("热更新失败：\(err.localizedDescription)", isError: true)
            }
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
        let params: [String: Any] = [
            "enable_agent_logs": agentLogsCheck.state == .on,
            "enable_git_docs": gitDocsCheck.state == .on,
            "enable_wechat": wechatCheck.state == .on,
            "enable_notifications": notifyCheck.state == .on,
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

    @objc private func onOpenFDAClicked() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func onWechatBootstrapClicked() {
        setBusy(true, message: "正在拉取近 30 天微信历史记录并推送至 Brain…")
        bridge.call("wechat_bootstrap", params: ["days": 30]) { [weak self] res in
            guard let self else { return }
            self.setBusy(false)
            switch res {
            case .success(let data):
                let fl = (data["flushed"] as? [String: Any]) ?? [:]
                let sent = (fl["sent"] as? Int) ?? 0
                self.setFooter("微信冷启动完成：已上传 \(sent) 批历史会话")
                self.refreshStatus()
            case .failure(let err):
                self.setFooter("微信冷启动失败：\(err.localizedDescription)", isError: true)
            }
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
    private var signalSources: [DispatchSourceSignal] = []

    private let bridge = EdgeIPCBridge()
    private let toast = EdgeToastPresenter()
    private lazy var mainWindow = EdgeMainWindowController(bridge: bridge)
    private var pendingPairingURI: String?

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
        setupStatusBar()
        wireBridgeAndToast()
        bridge.start()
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
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "打开 Better Me Edge…", action: #selector(openOverview), keyEquivalent: "o"))
        menu.addItem(NSMenuItem(title: "快捷对话…", action: #selector(openQuickChat), keyEquivalent: "k"))
        menu.addItem(NSMenuItem(title: "立即同步一次", action: #selector(triggerSync), keyEquivalent: "s"))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "授予完全磁盘访问权限（微信）…", action: #selector(openFullDiskAccess), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "检查更新…", action: #selector(openUpdateCheck), keyEquivalent: ""))
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "重启后台采集引擎", action: #selector(restartEngine), keyEquivalent: "r"))
        menu.addItem(NSMenuItem(title: "退出 Better Me Edge", action: #selector(quitApp), keyEquivalent: "q"))
        statusItem.menu = menu
    }

    private func wireBridgeAndToast() {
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
            let paired = (info["paired"] as? Bool) ?? false
            let ver = (info["edge_version"] as? String) ?? ""
            self.statusMenuItem.title = paired ? "● 已连接 Brain (v\(ver))" : "○ 尚未配对 Brain (v\(ver))"
            self.mainWindow.refreshStatus()
            if let uri = self.pendingPairingURI {
                self.pendingPairingURI = nil
                self.mainWindow.fillPairingURI(uri)
            } else if !paired {
                self.mainWindow.showTab("overview")
            }
        }

        bridge.onEvent = { [weak self] ename, data in
            guard let self else { return }
            switch ename {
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
                let cnt = (data["on_next_chat_count"] as? Int) ?? 0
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
