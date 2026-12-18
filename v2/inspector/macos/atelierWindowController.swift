import AppKit
import Darwin
import Foundation
import WebKit

struct AtelierLaunchConfig: Equatable, Sendable {
    var port: Int = 8420
    var preset: AtelierGlassPreset = .clear
    var appearance: AtelierAppearance = .dark
    var mode: String? = nil
    var smokeTestSeconds: Double? = nil
    var controlMaterial: AtelierControlMaterial? = nil

    var targetURL: URL {
        if let m = mode, !m.isEmpty {
            return URL(string: "http://127.0.0.1:\(port)/?glass=1&mode=\(m)")!
        }
        return URL(string: "http://127.0.0.1:\(port)/?glass=1")!
    }

    static func parse(_ args: [String]) -> AtelierLaunchConfig {
        var cfg = AtelierLaunchConfig()
        var i = 0
        while i < args.count {
            let a = args[i]
            if a == "--port", i + 1 < args.count, let p = Int(args[i + 1]), (1...65535).contains(p) {
                cfg.port = p
                i += 2
                continue
            }
            if a == "--preset", i + 1 < args.count, let pr = AtelierGlassPreset(rawValue: args[i + 1].lowercased()) {
                cfg.preset = pr
                i += 2
                continue
            }
            if a == "--theme", i + 1 < args.count, let ap = AtelierAppearance(rawValue: args[i + 1].lowercased()) {
                cfg.appearance = ap
                i += 2
                continue
            }
            if a == "--mode", i + 1 < args.count {
                cfg.mode = args[i + 1]
                i += 2
                continue
            }
            if a == "--smoke-test", i + 1 < args.count, let s = Double(args[i + 1]), s > 0 {
                cfg.smokeTestSeconds = s
                i += 2
                continue
            }
            // Exercises the pre-macOS 26 and Reduce Transparency backings of the appearance control.
            if a == "--control-material", i + 1 < args.count, let m = AtelierControlMaterial(rawValue: args[i + 1]) {
                cfg.controlMaterial = m
                i += 2
                continue
            }
            i += 1
        }
        return cfg
    }
}

@MainActor
private final class WeakMessageProxy: NSObject, WKScriptMessageHandler {
    weak var target: AtelierWindowController?

    init(target: AtelierWindowController) {
        self.target = target
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.handleBridgeMessage(message)
    }
}

private struct AtelierSmokeCheck: Encodable {
    let name: String
    let pass: Bool
    let measured: String
    let expected: String
}

private struct AtelierSmokeReport: Encodable {
    let ok: Bool
    let failures: [String]
    let url: String
    let pageLoaded: Bool
    let bridgeVerified: Bool
    let windowOpaque: Bool
    let glassMaterial: String
    let preset: String
    let theme: String
    let appearance: String
    let insets: AtelierInsets
    let contrastRatio: Double
    let checks: [AtelierSmokeCheck]
}

/// Values read from the page by the smoke probe.
private struct AtelierDomProbe: Decodable {
    let readyState: String
    let fontsStatus: String
    let dataTheme: String
    let bodyBackground: String
    let bodyColor: String
    let appShell: Bool
    let rootChildren: Int
    let fontCheck: Bool
    let fontFaceLoaded: Bool
    let bridgeNative: Bool
    let bridgeTheme: String
    let bridgeAppearance: String
    let mode: String?
    let renderedMode: String?
    let secondaryColor: String?
    let secondaryBackground: String?
    let toolbarHeight: Double?
    let searchLeft: Double?
    let searchRight: Double?

    var ready: Bool {
        readyState == "complete" && fontsStatus == "loaded" && rootChildren > 0
    }
}

/// What the page showed after the native appearance control was pressed and then restored.
private struct AtelierControlRoundTrip {
    let flipped: String
    let flippedExpected: String
    let flippedWindowGround: Bool
    let restored: String
    let restoredExpected: String
}

private struct AtelierRGBA: Equatable {
    var r: Double
    var g: Double
    var b: Double
    var a: Double

    var rgb8: [Int] {
        [Int(r.rounded()), Int(g.rounded()), Int(b.rounded())]
    }

    var hexString: String {
        String(format: "#%02X%02X%02X alpha %.3f", rgb8[0], rgb8[1], rgb8[2], a)
    }

    /// WCAG 2.x relative luminance of an sRGB colour.
    var relativeLuminance: Double {
        func channel(_ v: Double) -> Double {
            let s = v / 255.0
            return s <= 0.03928 ? s / 12.92 : pow((s + 0.055) / 1.055, 2.4)
        }
        return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
    }

    static func contrastRatio(_ x: AtelierRGBA, _ y: AtelierRGBA) -> Double {
        let lx = x.relativeLuminance
        let ly = y.relativeLuminance
        return (max(lx, ly) + 0.05) / (min(lx, ly) + 0.05)
    }

    /// Parses the `rgb(r, g, b)` and `rgba(r, g, b, a)` strings that `getComputedStyle` returns.
    static func parseCSS(_ text: String) -> AtelierRGBA? {
        let trimmed = text.trimmingCharacters(in: .whitespaces).lowercased()
        guard trimmed.hasPrefix("rgb") else { return nil }
        let body = trimmed.drop(while: { $0 != "(" }).dropFirst().prefix(while: { $0 != ")" })
        let parts = body
            .split(whereSeparator: { $0 == "," || $0 == " " || $0 == "/" })
            .compactMap { Double($0) }
        guard parts.count >= 3 else { return nil }
        return AtelierRGBA(r: parts[0], g: parts[1], b: parts[2], a: parts.count >= 4 ? parts[3] : 1)
    }

    init(r: Double, g: Double, b: Double, a: Double) {
        self.r = r
        self.g = g
        self.b = b
        self.a = a
    }

    init?(_ color: NSColor) {
        guard let c = color.usingColorSpace(.sRGB) else { return nil }
        self.init(
            r: Double(c.redComponent) * 255,
            g: Double(c.greenComponent) * 255,
            b: Double(c.blueComponent) * 255,
            a: Double(c.alphaComponent)
        )
    }
}

@MainActor
final class AtelierWindowController: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    static let bridgeHandlerName = "atelierGlass"

    /// Height of the toolbar the web app draws at the top of the page.
    static let webToolbarHeight: CGFloat = 52

    let config: AtelierLaunchConfig
    let window: AtelierGlassWindow
    private let groundView: AtelierOpaqueContentView
    private let appearanceControl = AtelierAppearanceControlView()
    private let webView: WKWebView
    private let userContentController = WKUserContentController()
    private let statusLabel = NSTextField(labelWithString: "")

    var onStateChange: ((AtelierGlassState) -> Void)?

    private var preset: AtelierGlassPreset
    private var appearance: AtelierAppearance
    private var systemTheme: AtelierTheme
    private var insets = AtelierInsets(leading: 0, trailing: 0, top: 0)
    private var pageLoaded = false
    private var lastLoadError: String?
    private var loadRetryCount = 0
    private var retryTimer: Timer?
    private var smokeTimer: Timer?
    private var smokeAttempts = 0
    private var smokeEmitted = false
    private var accessibilityObserver: NSObjectProtocol?
    private var systemAppearanceObservation: NSKeyValueObservation?
    private var managedServerProcess: Process?

    private var theme: AtelierTheme {
        appearance.resolved(system: systemTheme)
    }

    var currentState: AtelierGlassState {
        AtelierGlassState(preset: preset, theme: theme, appearance: appearance, insets: insets)
    }

    init(config: AtelierLaunchConfig) {
        self.config = config
        self.preset = config.preset
        self.appearance = config.appearance
        self.systemTheme = AtelierTheme.system

        let screenRect = NSScreen.main?.visibleFrame ?? CGRect(x: 0, y: 0, width: 1440, height: 900)
        let w = min(1420, max(980, screenRect.width - 80))
        let h = min(920, max(700, screenRect.height - 60))
        let originX = screenRect.midX - (w / 2)
        let originY = screenRect.midY - (h / 2)
        let initialFrame = CGRect(x: originX, y: originY, width: w, height: h)

        self.window = AtelierGlassWindow(
            contentRect: initialFrame,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        self.groundView = AtelierOpaqueContentView(frame: CGRect(origin: .zero, size: initialFrame.size))

        let webConfig = WKWebViewConfiguration()
        webConfig.userContentController = userContentController
        self.webView = WKWebView(frame: .zero, configuration: webConfig)

        super.init()
        appearanceControl.forcedMaterial = config.controlMaterial
        configureWindow()
        configureWebView()
        configureAppearanceControl()
        applyAppearance()
        installInitialBridgeScript()
        installObservers()
    }

    func start() {
        ensureLocalServerRunning()
        applyAppearance()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        window.layoutIfNeeded()
        insets = measureInsets()
        installInitialBridgeScript()
        loadTargetURL()
        onStateChange?(currentState)

        if let sec = config.smokeTestSeconds {
            smokeTimer = Timer.scheduledTimer(withTimeInterval: sec, repeats: false) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.runSmokeProbe()
                }
            }
        }
    }

    private func isPortListening(_ port: Int) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var tv = timeval(tv_sec: 0, tv_usec: 250_000)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(port).bigEndian
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
        let res = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return res == 0
    }

    private func locateRepoRoot() -> URL? {
        let fm = FileManager.default
        var candidates: [URL] = []
        var cur = Bundle.main.bundleURL.resolvingSymlinksInPath()
        for _ in 0..<8 {
            candidates.append(cur)
            cur = cur.deletingLastPathComponent()
        }
        candidates.append(URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("projects/active/corpus-warehouse"))
        for dir in candidates {
            let py = dir.appendingPathComponent("v2/.venv/bin/python").path
            let srv = dir.appendingPathComponent("v2/inspector/server.py").path
            if fm.isExecutableFile(atPath: py) && fm.fileExists(atPath: srv) {
                return dir
            }
        }
        return nil
    }

    private func ensureLocalServerRunning() {
        guard managedServerProcess == nil else { return }
        if isPortListening(config.port) { return }
        guard let repoRoot = locateRepoRoot() else { return }

        let proc = Process()
        proc.executableURL = repoRoot.appendingPathComponent("v2/.venv/bin/python")
        proc.arguments = [
            repoRoot.appendingPathComponent("v2/inspector/server.py").path,
            "--port",
            String(config.port),
        ]
        proc.currentDirectoryURL = repoRoot

        var env = ProcessInfo.processInfo.environment
        let home = NSHomeDirectory()
        let extraPath = "\(home)/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = env["PATH"].map { "\($0):\(extraPath)" } ?? extraPath
        env["HOME"] = home
        proc.environment = env

        let logDir = URL(fileURLWithPath: home).appendingPathComponent("Library/Logs/tfInsights")
        try? FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
        let logFile = logDir.appendingPathComponent("server.log")
        if !FileManager.default.fileExists(atPath: logFile.path) {
            FileManager.default.createFile(atPath: logFile.path, contents: nil)
        }
        if let fh = try? FileHandle(forWritingTo: logFile) {
            fh.seekToEndOfFile()
            proc.standardOutput = fh
            proc.standardError = fh
        }
        do {
            try proc.run()
            managedServerProcess = proc
        } catch {
            managedServerProcess = nil
        }
    }

    func shutdown() {
        retryTimer?.invalidate()
        smokeTimer?.invalidate()
        systemAppearanceObservation?.invalidate()
        systemAppearanceObservation = nil
        if let obs = accessibilityObserver {
            NSWorkspace.shared.notificationCenter.removeObserver(obs)
            accessibilityObserver = nil
        }
        userContentController.removeScriptMessageHandler(forName: Self.bridgeHandlerName)
        if let proc = managedServerProcess, proc.isRunning {
            proc.terminate()
        }
        managedServerProcess = nil
    }

    // MARK: Window

    private func configureWindow() {
        window.delegate = self
        window.title = "TF Insights"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.titlebarSeparatorStyle = .none
        window.isOpaque = true
        window.backgroundColor = theme.groundColor
        window.hasShadow = true
        window.isReleasedWhenClosed = false
        window.isMovableByWindowBackground = false
        window.minSize = NSSize(width: 760, height: 540)

        // An empty unified toolbar gives the titlebar the 52pt height of the web toolbar,
        // which centres the traffic lights and the appearance control in it.
        let toolbar = NSToolbar(identifier: "tfInsightsTitlebar")
        toolbar.displayMode = .iconOnly
        toolbar.allowsUserCustomization = false
        toolbar.showsBaselineSeparator = false
        window.toolbar = toolbar
        window.toolbarStyle = .unified

        window.contentView = groundView
    }

    private func configureWebView() {
        let proxy = WeakMessageProxy(target: self)
        userContentController.add(proxy, name: Self.bridgeHandlerName)

        webView.translatesAutoresizingMaskIntoConstraints = false
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.underPageBackgroundColor = theme.groundColor
        webView.isInspectable = true
        // The ground view shows until the first page has painted, so launch never flashes white.
        webView.alphaValue = 0

        groundView.addSubview(webView)
        NSLayoutConstraint.activate([
            webView.leadingAnchor.constraint(equalTo: groundView.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: groundView.trailingAnchor),
            webView.topAnchor.constraint(equalTo: groundView.topAnchor),
            webView.bottomAnchor.constraint(equalTo: groundView.bottomAnchor),
        ])

        statusLabel.translatesAutoresizingMaskIntoConstraints = false
        statusLabel.isHidden = true
        statusLabel.alignment = .center
        statusLabel.font = NSFont.systemFont(ofSize: 13)
        statusLabel.textColor = NSColor.labelColor
        groundView.addSubview(statusLabel)
        NSLayoutConstraint.activate([
            statusLabel.centerXAnchor.constraint(equalTo: groundView.centerXAnchor),
            statusLabel.centerYAnchor.constraint(equalTo: groundView.centerYAnchor),
        ])
    }

    private func configureAppearanceControl() {
        appearanceControl.onSelect = { [weak self] choice in
            self?.setAppearance(choice)
        }
        let accessory = NSTitlebarAccessoryViewController()
        accessory.layoutAttribute = .trailing
        accessory.view = appearanceControl
        window.addTitlebarAccessoryViewController(accessory)
    }

    private func installObservers() {
        accessibilityObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.applyAppearance()
            }
        }

        // Auto follows the system: the app sets no appearance of its own, so this is the system value.
        systemAppearanceObservation = NSApp.observe(\.effectiveAppearance, options: [.new]) { [weak self] _, _ in
            Task { @MainActor in
                self?.systemAppearanceDidChange()
            }
        }
    }

    private func systemAppearanceDidChange() {
        let next = AtelierTheme.system
        guard next != systemTheme else { return }
        let before = theme
        systemTheme = next
        guard theme != before else { return }
        applyAppearance()
        notifyStateChanged()
    }

    /// Paints the theme ground on the window, the content container, and the web view,
    /// and restyles the bounded appearance control.
    private func applyAppearance() {
        let resolved = theme
        window.appearance = NSAppearance(named: resolved.appearanceName)
        window.backgroundColor = resolved.groundColor
        groundView.apply(theme: resolved)
        webView.underPageBackgroundColor = resolved.groundColor
        appearanceControl.apply(preset: preset, theme: resolved, selected: appearance)
    }

    private func measureInsets() -> AtelierInsets {
        var leading: CGFloat = 0
        if !window.styleMask.contains(.fullScreen),
           let zoom = window.standardWindowButton(.zoomButton),
           !zoom.isHidden {
            leading = zoom.convert(zoom.bounds, to: nil).maxX + 12
        }
        let top = max(0, window.frame.height - window.contentLayoutRect.maxY)
        let trailing = AtelierAppearanceControlView.occupiedWidth
        return AtelierInsets(
            leading: Int(leading.rounded()),
            trailing: Int(trailing.rounded()),
            top: Int(top.rounded())
        )
    }

    private func refreshInsets() {
        let next = measureInsets()
        guard next != insets else { return }
        insets = next
        notifyStateChanged()
    }

    // MARK: State changes

    func setPreset(_ next: AtelierGlassPreset) {
        guard preset != next else { return }
        preset = next
        applyAppearance()
        notifyStateChanged()
    }

    func cyclePreset() {
        setPreset(preset.next)
    }

    func setAppearance(_ next: AtelierAppearance) {
        guard appearance != next else { return }
        appearance = next
        applyAppearance()
        notifyStateChanged()
    }

    /// Older web builds post the resolved theme. A value equal to the theme already shown
    /// changes nothing, so Auto stays selected when the page echoes it back.
    func setTheme(_ next: AtelierTheme) {
        guard theme != next else { return }
        setAppearance(next == .dark ? .dark : .light)
    }

    func toggleTheme() {
        setAppearance(theme == .light ? .dark : .light)
    }

    func reloadPage() {
        loadRetryCount = 0
        statusLabel.isHidden = true
        installInitialBridgeScript()
        if webView.url != nil {
            webView.reload()
        } else {
            loadTargetURL()
        }
    }

    private func loadTargetURL() {
        let req = URLRequest(
            url: config.targetURL,
            cachePolicy: .reloadIgnoringLocalCacheData,
            timeoutInterval: 15
        )
        webView.load(req)
    }

    // MARK: Bridge

    private func installInitialBridgeScript() {
        let json = currentState.toJSONString()
        let source = """
        window.__atelierGlass = \(json);
        if (document.documentElement) {
          document.documentElement.setAttribute("data-theme", window.__atelierGlass.theme);
        }
        """
        let script = WKUserScript(
            source: source,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        userContentController.removeAllUserScripts()
        userContentController.addUserScript(script)
    }

    private func notifyStateChanged() {
        installInitialBridgeScript()
        pushStateToWebView()
        onStateChange?(currentState)
    }

    private func pushStateToWebView() {
        let json = currentState.toJSONString()
        let js = """
        window.__atelierGlass = \(json);
        window.dispatchEvent(new CustomEvent("atelier-glass-state", { detail: \(json) }));
        """
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    func handleBridgeMessage(_ message: WKScriptMessage) {
        guard message.name == Self.bridgeHandlerName,
              let payload = message.body as? [String: Any],
              let action = payload["action"] as? String else {
            return
        }
        switch action {
        case "setPreset":
            if let raw = payload["preset"] as? String, let p = AtelierGlassPreset(rawValue: raw.lowercased()) {
                setPreset(p)
            }
        case "cyclePreset":
            cyclePreset()
        case "setAppearance":
            if let raw = payload["appearance"] as? String, let a = AtelierAppearance(rawValue: raw.lowercased()) {
                setAppearance(a)
            }
        case "setTheme":
            if let raw = payload["theme"] as? String, let t = AtelierTheme(rawValue: raw.lowercased()) {
                setTheme(t)
            }
        case "startWindowDrag":
            _ = window.startInteractiveDrag()
        case "getState":
            pushStateToWebView()
        default:
            break
        }
    }

    // MARK: Navigation

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        pageLoaded = true
        lastLoadError = nil
        loadRetryCount = 0
        retryTimer?.invalidate()
        statusLabel.isHidden = true
        webView.alphaValue = 1
        insets = measureInsets()
        installInitialBridgeScript()
        pushStateToWebView()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        handleLoadFailure(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        handleLoadFailure(error)
    }

    private func handleLoadFailure(_ error: Error) {
        let nsErr = error as NSError
        if nsErr.domain == NSURLErrorDomain && nsErr.code == NSURLErrorCancelled { return }
        lastLoadError = "\(nsErr.domain) \(nsErr.code): \(nsErr.localizedDescription)"
        loadRetryCount += 1
        if loadRetryCount <= 25 {
            if loadRetryCount >= 2 {
                statusLabel.stringValue = "Starting TF Insights backend on \(config.targetURL.absoluteString)…"
                statusLabel.isHidden = false
            }
            retryTimer?.invalidate()
            retryTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: false) { [weak self] _ in
                MainActor.assumeIsolated { self?.loadTargetURL() }
            }
        } else {
            statusLabel.stringValue = "Could not connect to \(config.targetURL.absoluteString)"
            statusLabel.isHidden = false
        }
    }

    // MARK: Window delegate

    func windowWillClose(_ notification: Notification) {
        shutdown()
    }

    func windowDidEnterFullScreen(_ notification: Notification) {
        refreshInsets()
    }

    func windowDidExitFullScreen(_ notification: Notification) {
        refreshInsets()
    }

    func windowDidResize(_ notification: Notification) {
        refreshInsets()
    }

    func windowDidEndLiveResize(_ notification: Notification) {
        refreshInsets()
    }

    // MARK: Smoke test

    private static let smokeMaxAttempts = 12
    private static let smokeRetryInterval: TimeInterval = 0.5

    private static let smokeProbeJS = """
    (() => {
      const cs = getComputedStyle(document.body);
      const root = document.getElementById("root");
      const fonts = document.fonts;
      let fontCheck = false;
      let fontFaceLoaded = false;
      try {
        fontCheck = fonts.check("13px Sohne");
        fonts.forEach((f) => {
          if (f.family.replace(/["']/g, "") === "Sohne" && f.status === "loaded") fontFaceLoaded = true;
        });
      } catch (e) {}
      const bridge = window.__atelierGlass || {};
      const appEl = document.querySelector(".tf-app");
      const navEl = document.querySelector(".tf-nav-item:not(.is-active)") || document.querySelector(".tf-nav-item");
      const sideEl = document.querySelector(".tf-side");
      const barEl = document.querySelector(".tf-bar");
      const searchEl = document.querySelector(".tf-search");
      const barRect = barEl ? barEl.getBoundingClientRect() : null;
      const searchRect = searchEl ? searchEl.getBoundingClientRect() : null;
      return JSON.stringify({
        readyState: document.readyState,
        fontsStatus: fonts ? fonts.status : "unsupported",
        dataTheme: document.documentElement.dataset.theme || "",
        bodyBackground: cs.backgroundColor,
        bodyColor: cs.color,
        appShell: appEl !== null,
        rootChildren: root ? root.childElementCount : 0,
        fontCheck: fontCheck,
        fontFaceLoaded: fontFaceLoaded,
        bridgeNative: bridge.native === true,
        bridgeTheme: String(bridge.theme || ""),
        bridgeAppearance: String(bridge.appearance || ""),
        mode: new URLSearchParams(location.search).get("mode"),
        renderedMode: appEl ? appEl.getAttribute("data-mode") : null,
        secondaryColor: navEl ? getComputedStyle(navEl).color : null,
        secondaryBackground: sideEl ? getComputedStyle(sideEl).backgroundColor : null,
        toolbarHeight: barRect ? barRect.height : null,
        searchLeft: searchRect ? searchRect.left : null,
        searchRight: searchRect ? searchRect.right : null,
      });
    })()
    """

    /// Reads the page once it has loaded and its fonts are ready. Retries for a few seconds,
    /// then reports whatever was measured together with the reason it was not ready.
    private func runSmokeProbe() {
        guard !smokeEmitted else { return }
        smokeAttempts += 1
        let lastAttempt = smokeAttempts >= Self.smokeMaxAttempts

        guard pageLoaded else {
            if lastAttempt {
                let reason = lastLoadError.map { "page did not finish loading: \($0)" }
                    ?? "page did not finish loading before the smoke deadline"
                finishSmokeTest(
                    probe: nil,
                    probeError: reason,
                    snapshotMinAlpha: nil,
                    toolbarMouseDowns: nil,
                    controlRoundTrip: nil
                )
            } else {
                scheduleSmokeRetry()
            }
            return
        }

        webView.evaluateJavaScript(Self.smokeProbeJS) { [weak self] result, error in
            let text = result as? String
            let errorText = error.map { String(describing: $0) }
            MainActor.assumeIsolated {
                guard let self, !self.smokeEmitted else { return }
                var probe: AtelierDomProbe?
                var probeError = errorText
                if let text, let data = text.data(using: .utf8) {
                    do {
                        probe = try JSONDecoder().decode(AtelierDomProbe.self, from: data)
                    } catch {
                        probeError = "probe result could not be decoded: \(error)"
                    }
                } else if probeError == nil {
                    probeError = "probe returned no value"
                }
                if let p = probe, !p.ready, !lastAttempt {
                    self.scheduleSmokeRetry()
                    return
                }
                if probe == nil, !lastAttempt {
                    self.scheduleSmokeRetry()
                    return
                }
                Task { @MainActor in
                    let mouseDowns = await self.probeToolbarClick()
                    let roundTrip = await self.probeAppearanceControl()
                    self.sampleWebSnapshot { minAlpha in
                        self.finishSmokeTest(
                            probe: probe,
                            probeError: probeError,
                            snapshotMinAlpha: minAlpha,
                            toolbarMouseDowns: mouseDowns,
                            controlRoundTrip: roundTrip
                        )
                    }
                }
            }
        }
    }

    /// Centre of the web toolbar between the traffic lights and the appearance control, in window coordinates.
    private var toolbarProbePoint: NSPoint {
        let freeLeft = CGFloat(insets.leading)
        let freeRight = window.frame.width - CGFloat(insets.trailing)
        return NSPoint(x: (freeLeft + freeRight) / 2, y: window.frame.height - (Self.webToolbarHeight / 2))
    }

    /// Sends two clicks through the window's normal event path at the centre of the web toolbar
    /// and returns how many `mousedown` events the page received. The first click can be spent
    /// on making the window key, so the check needs one or more.
    private func probeToolbarClick() async -> Int? {
        guard pageLoaded else { return nil }
        let install = """
        window.__tfSmokeMouseDowns = 0;
        window.addEventListener("mousedown", () => { window.__tfSmokeMouseDowns += 1; }, true);
        true
        """
        guard (try? await webView.evaluateJavaScript(install)) != nil else { return nil }
        window.makeKey()
        for _ in 0..<2 {
            sendToolbarClick()
            try? await Task.sleep(for: .milliseconds(180))
        }
        let result = try? await webView.evaluateJavaScript("window.__tfSmokeMouseDowns || 0")
        return (result as? NSNumber)?.intValue
    }

    /// Presses the opposite theme on the native control, reads what the page shows, then presses
    /// the original choice again. Each reading is "appearance:theme:data-theme" as the page sees it.
    private func probeAppearanceControl() async -> AtelierControlRoundTrip? {
        guard pageLoaded else { return nil }
        let original = appearance
        let originalTheme = theme
        let other: AtelierAppearance = originalTheme == .dark ? .light : .dark
        let read = """
        [(window.__atelierGlass || {}).appearance, (window.__atelierGlass || {}).theme,
         document.documentElement.dataset.theme].join(":")
        """
        appearanceControl.press(other)
        try? await Task.sleep(for: .milliseconds(350))
        let flipped = (try? await webView.evaluateJavaScript(read)) as? String ?? "unreadable"
        let flippedGround = AtelierRGBA(window.backgroundColor)?.rgb8 == other.resolved(system: systemTheme).groundRGB
        appearanceControl.press(original)
        try? await Task.sleep(for: .milliseconds(350))
        let restored = (try? await webView.evaluateJavaScript(read)) as? String ?? "unreadable"
        return AtelierControlRoundTrip(
            flipped: flipped,
            flippedExpected: "\(other.rawValue):\(other.rawValue):\(other.rawValue)",
            flippedWindowGround: flippedGround,
            restored: restored,
            restoredExpected: "\(original.rawValue):\(originalTheme.rawValue):\(originalTheme.rawValue)"
        )
    }

    private func sendToolbarClick() {
        let point = toolbarProbePoint
        for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
            guard let event = NSEvent.mouseEvent(
                with: type,
                location: point,
                modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime,
                windowNumber: window.windowNumber,
                context: nil,
                eventNumber: 0,
                clickCount: 1,
                pressure: type == .leftMouseDown ? 1 : 0
            ) else { continue }
            window.sendEvent(event)
        }
    }

    private func scheduleSmokeRetry() {
        smokeTimer?.invalidate()
        smokeTimer = Timer.scheduledTimer(withTimeInterval: Self.smokeRetryInterval, repeats: false) { [weak self] _ in
            MainActor.assumeIsolated { self?.runSmokeProbe() }
        }
    }

    /// Renders the web view and returns the lowest alpha found on a 64 by 64 grid of its pixels.
    /// 255 means every sampled region is fully opaque.
    private func sampleWebSnapshot(_ done: @escaping @MainActor (Int?) -> Void) {
        webView.takeSnapshot(with: nil) { image, _ in
            let minAlpha = image.flatMap { Self.minimumAlpha(of: $0) }
            MainActor.assumeIsolated {
                done(minAlpha)
            }
        }
    }

    private nonisolated static func minimumAlpha(of image: NSImage) -> Int? {
        guard let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return nil }
        let side = 64
        var pixels = [UInt8](repeating: 0, count: side * side * 4)
        let drew: Bool = pixels.withUnsafeMutableBytes { buffer in
            guard let ctx = CGContext(
                data: buffer.baseAddress,
                width: side,
                height: side,
                bitsPerComponent: 8,
                bytesPerRow: side * 4,
                space: CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB(),
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ) else { return false }
            ctx.interpolationQuality = .none
            ctx.draw(cg, in: CGRect(x: 0, y: 0, width: side, height: side))
            return true
        }
        guard drew else { return nil }
        var lowest = 255
        var i = 3
        while i < pixels.count {
            lowest = min(lowest, Int(pixels[i]))
            i += 4
        }
        return lowest
    }

    private func finishSmokeTest(
        probe: AtelierDomProbe?,
        probeError: String?,
        snapshotMinAlpha: Int?,
        toolbarMouseDowns: Int?,
        controlRoundTrip: AtelierControlRoundTrip?
    ) {
        guard !smokeEmitted else { return }
        smokeEmitted = true

        let resolved = theme
        let ground = resolved.groundRGB
        let groundText = String(format: "#%02X%02X%02X alpha 1.000", ground[0], ground[1], ground[2])
        var checks: [AtelierSmokeCheck] = []
        func check(_ name: String, _ pass: Bool, measured: String, expected: String) {
            checks.append(AtelierSmokeCheck(name: name, pass: pass, measured: measured, expected: expected))
        }

        // Native backing.
        check("windowOpaque", window.isOpaque, measured: String(window.isOpaque), expected: "true")
        let windowBg = AtelierRGBA(window.backgroundColor)
        check(
            "windowBackgroundIsGround",
            windowBg.map { $0.rgb8 == ground && $0.a == 1 } ?? false,
            measured: windowBg?.hexString ?? "not an sRGB colour",
            expected: groundText
        )
        let underPage = AtelierRGBA(webView.underPageBackgroundColor)
        check(
            "underPageBackgroundIsGround",
            underPage.map { $0.rgb8 == ground && $0.a == 1 } ?? false,
            measured: underPage?.hexString ?? "not an sRGB colour",
            expected: groundText
        )
        check(
            "contentContainerOpaque",
            groundView.isOpaque && (groundView.layer?.backgroundColor?.alpha ?? 0) == 1,
            measured: "isOpaque \(groundView.isOpaque), layer alpha \(groundView.layer?.backgroundColor?.alpha ?? 0)",
            expected: "isOpaque true, layer alpha 1.0"
        )
        check(
            "webSnapshotOpaque",
            snapshotMinAlpha == 255,
            measured: snapshotMinAlpha.map { "lowest alpha \($0)" } ?? "no snapshot",
            expected: "lowest alpha 255"
        )

        // The web toolbar sits in the titlebar zone: clicks between the traffic lights
        // and the appearance control must reach the web view.
        let toolbarY = window.frame.height - (Self.webToolbarHeight / 2)
        let freeLeft = CGFloat(insets.leading) + 8
        let freeRight = window.frame.width - CGFloat(insets.trailing) - 8
        let probeXs = [0.0, 0.25, 0.5, 0.75, 1.0].map { freeLeft + (freeRight - freeLeft) * $0 }
        var hitNames: [String] = []
        var hitsReachWeb = true
        for x in probeXs {
            let hit = window.contentView?.superview?.hitTest(NSPoint(x: x, y: toolbarY))
            let reaches = hit.map { $0 === webView || $0.isDescendant(of: webView) } ?? false
            hitsReachWeb = hitsReachWeb && reaches
            hitNames.append("x \(Int(x)): \(hit.map { String(describing: type(of: $0)) } ?? "no view")")
        }
        check(
            "toolbarClicksReachWebView",
            hitsReachWeb,
            measured: hitNames.joined(separator: ", "),
            expected: "WKWebView or one of its subviews at all 5 points"
        )
        check(
            "toolbarClickReachesPage",
            (toolbarMouseDowns ?? 0) >= 1,
            measured: toolbarMouseDowns.map { "\($0) mousedown events from 2 clicks" } ?? "not measured",
            expected: ">= 1 mousedown event in the page"
        )
        let controlPoint = NSPoint(
            x: window.frame.width - AtelierAppearanceControlView.trailingMargin - (AtelierAppearanceControlView.capsuleWidth / 2),
            y: toolbarY
        )
        let controlHit = window.contentView?.superview?.hitTest(controlPoint)
        check(
            "appearanceControlReceivesClicks",
            controlHit.map { $0.isDescendant(of: appearanceControl) } ?? false,
            measured: controlHit.map { String(describing: type(of: $0)) } ?? "no view",
            expected: "a subview of the appearance control"
        )
        check(
            "titlebarHeight",
            insets.top == Int(Self.webToolbarHeight),
            measured: "\(insets.top)",
            expected: "\(Int(Self.webToolbarHeight))"
        )

        check(
            "appearanceControlUpdatesPage",
            controlRoundTrip.map {
                $0.flipped == $0.flippedExpected && $0.flippedWindowGround && $0.restored == $0.restoredExpected
            } ?? false,
            measured: controlRoundTrip.map {
                "after press \($0.flipped), window ground matched \($0.flippedWindowGround), after restore \($0.restored)"
            } ?? "not measured",
            expected: controlRoundTrip.map {
                "after press \($0.flippedExpected), window ground matched true, after restore \($0.restoredExpected)"
            } ?? "page follows the native control"
        )

        // Page.
        check(
            "pageLoaded",
            pageLoaded,
            measured: pageLoaded ? "true" : (lastLoadError ?? "false"),
            expected: "true"
        )
        var contrast = 0.0
        if let p = probe {
            check("documentReady", p.readyState == "complete", measured: p.readyState, expected: "complete")
            check("fontsReady", p.fontsStatus == "loaded", measured: p.fontsStatus, expected: "loaded")
            check("dataThemeMatches", p.dataTheme == resolved.rawValue, measured: p.dataTheme, expected: resolved.rawValue)

            let bg = AtelierRGBA.parseCSS(p.bodyBackground)
            let ink = AtelierRGBA.parseCSS(p.bodyColor)
            check(
                "bodyBackgroundIsGround",
                bg.map { $0.rgb8 == ground && $0.a == 1 } ?? false,
                measured: p.bodyBackground,
                expected: "rgb(\(ground[0]), \(ground[1]), \(ground[2]))"
            )
            // A ratio is only meaningful between two opaque colours.
            let bothOpaque = bg?.a == 1 && ink?.a == 1
            if let bg, let ink, bothOpaque {
                contrast = (AtelierRGBA.contrastRatio(bg, ink) * 100).rounded() / 100
            }
            check(
                "bodyContrastAtLeast7",
                bothOpaque && contrast >= 7,
                measured: bothOpaque
                    ? "\(p.bodyColor) on \(p.bodyBackground) = \(contrast):1"
                    : "\(p.bodyColor) on \(p.bodyBackground): not measurable, a colour is not opaque",
                expected: ">= 7:1 between opaque colours"
            )
            check("appShellMounted", p.appShell, measured: String(p.appShell), expected: ".tf-app present")
            check("reactRootMounted", p.rootChildren > 0, measured: "\(p.rootChildren) children", expected: "> 0 children")
            check("fontCheckSohne", p.fontCheck, measured: String(p.fontCheck), expected: "document.fonts.check('13px Sohne') true")
            check("fontFaceSohneLoaded", p.fontFaceLoaded, measured: String(p.fontFaceLoaded), expected: "a loaded Sohne FontFace")
            check("bridgeNative", p.bridgeNative, measured: String(p.bridgeNative), expected: "true")
            check("bridgeThemeMatches", p.bridgeTheme == resolved.rawValue, measured: p.bridgeTheme, expected: resolved.rawValue)
            check(
                "bridgeAppearanceMatches",
                p.bridgeAppearance == appearance.rawValue,
                measured: p.bridgeAppearance,
                expected: appearance.rawValue
            )
            if let wanted = config.mode, !wanted.isEmpty {
                check("modeParam", p.mode == wanted, measured: p.mode ?? "null", expected: wanted)
                check("renderedModeMatches", p.renderedMode == wanted, measured: p.renderedMode ?? "null", expected: wanted)
            }
            if let secFgText = p.secondaryColor, let secBgText = p.secondaryBackground,
               let secFg = AtelierRGBA.parseCSS(secFgText), let secBg = AtelierRGBA.parseCSS(secBgText),
               secFg.a == 1 && secBg.a == 1 {
                let secContrast = (AtelierRGBA.contrastRatio(secBg, secFg) * 100).rounded() / 100
                check(
                    "secondaryNavContrastAtLeast4_5",
                    secContrast >= 4.5,
                    measured: "\(secFgText) on \(secBgText) = \(secContrast):1",
                    expected: ">= 4.5:1 between opaque colours"
                )
            } else {
                check(
                    "secondaryNavContrastAtLeast4_5",
                    false,
                    measured: "\(p.secondaryColor ?? "null") on \(p.secondaryBackground ?? "null")",
                    expected: ">= 4.5:1 between opaque colours"
                )
            }
            if let barH = p.toolbarHeight {
                let expectedBarH = Double(insets.top > 0 ? insets.top : Int(Self.webToolbarHeight))
                check(
                    "webToolbarHeightMatchesInset",
                    abs(barH - expectedBarH) <= 1.0,
                    measured: "\(Int(barH.rounded()))px",
                    expected: "\(Int(expectedBarH))px"
                )
            }
            if let sLeft = p.searchLeft, let sRight = p.searchRight {
                let clearLeading = sLeft >= Double(insets.leading)
                let clearTrailing = sRight <= Double(window.frame.width) - Double(insets.trailing)
                check(
                    "toolbarSearchClearsNativeControls",
                    clearLeading && clearTrailing,
                    measured: "[\(Int(sLeft.rounded())), \(Int(sRight.rounded()))] vs [\(insets.leading), \(Int(window.frame.width) - insets.trailing)]",
                    expected: "search box strictly inside leading and trailing native insets"
                )
            }
        } else {
            check("domProbe", false, measured: probeError ?? "no result", expected: "probe values from the page")
        }

        let failures = checks.filter { !$0.pass }.map { "\($0.name): measured \($0.measured), expected \($0.expected)" }
        let report = AtelierSmokeReport(
            ok: failures.isEmpty,
            failures: failures,
            url: config.targetURL.absoluteString,
            pageLoaded: pageLoaded,
            bridgeVerified: probe?.bridgeNative ?? false,
            windowOpaque: window.isOpaque,
            glassMaterial: appearanceControl.materialName,
            preset: preset.rawValue,
            theme: resolved.rawValue,
            appearance: appearance.rawValue,
            insets: insets,
            contrastRatio: contrast,
            checks: checks
        )
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        if let data = try? enc.encode(report), let line = String(data: data, encoding: .utf8) {
            FileHandle.standardOutput.write(Data((line + "\n").utf8))
            fflush(stdout)
        }
        shutdown()
        exit(report.ok ? 0 : 1)
    }
}
