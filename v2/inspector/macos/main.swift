import AppKit
import Darwin
import Foundation

@MainActor
final class AtelierAppDelegate: NSObject, NSApplicationDelegate {
    private let config: AtelierLaunchConfig
    private var controller: AtelierWindowController?
    private var presetItems: [AtelierGlassPreset: NSMenuItem] = [:]
    private var appearanceItems: [AtelierAppearance: NSMenuItem] = [:]
    private var signalSources: [DispatchSourceSignal] = []

    init(config: AtelierLaunchConfig) {
        self.config = config
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        installMenus()
        installSignalHandlers()

        let wc = AtelierWindowController(config: config)
        wc.onStateChange = { [weak self] state in
            self?.syncMenu(state)
        }
        controller = wc
        wc.start()
    }

    func applicationWillTerminate(_ notification: Notification) {
        controller?.shutdown()
        for src in signalSources { src.cancel() }
        signalSources.removeAll()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            controller?.window.makeKeyAndOrderFront(nil)
        }
        return true
    }

    private func installMenus() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        let appMenu = NSMenu(title: "TF Insights")
        appMenu.addItem(withTitle: "About TF Insights", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide TF Insights", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit TF Insights", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = NSMenuItem(title: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(redo)
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "View")

        let cycleGlass = NSMenuItem(title: "Cycle Liquid Glass Style", action: #selector(cycleGlassAction), keyEquivalent: "g")
        cycleGlass.keyEquivalentModifierMask = [.command, .shift]
        cycleGlass.target = self
        viewMenu.addItem(cycleGlass)

        let presetSubItem = NSMenuItem(title: "Liquid Glass Style", action: nil, keyEquivalent: "")
        let presetSub = NSMenu(title: "Liquid Glass Style")
        for p in AtelierGlassPreset.allCases {
            let item = NSMenuItem(title: p.displayName, action: #selector(selectPresetAction(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = p.rawValue
            presetSub.addItem(item)
            presetItems[p] = item
        }
        presetSubItem.submenu = presetSub
        viewMenu.addItem(presetSubItem)

        let themeItem = NSMenuItem(title: "Toggle Light / Dark", action: #selector(toggleThemeAction), keyEquivalent: "t")
        themeItem.keyEquivalentModifierMask = [.command, .shift]
        themeItem.target = self
        viewMenu.addItem(themeItem)

        let appearanceSubItem = NSMenuItem(title: "Appearance", action: nil, keyEquivalent: "")
        let appearanceSub = NSMenu(title: "Appearance")
        for a in AtelierAppearance.allCases {
            let item = NSMenuItem(title: a.displayName, action: #selector(selectAppearanceAction(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = a.rawValue
            appearanceSub.addItem(item)
            appearanceItems[a] = item
        }
        appearanceSubItem.submenu = appearanceSub
        viewMenu.addItem(appearanceSubItem)

        viewMenu.addItem(.separator())

        let reload = NSMenuItem(title: "Reload", action: #selector(reloadAction), keyEquivalent: "r")
        reload.target = self
        viewMenu.addItem(reload)

        viewItem.submenu = viewMenu
        mainMenu.addItem(viewItem)

        NSApp.mainMenu = mainMenu
    }

    private func syncMenu(_ state: AtelierGlassState) {
        for (p, item) in presetItems {
            item.state = (p.rawValue == state.preset) ? .on : .off
        }
        for (a, item) in appearanceItems {
            item.state = (a.rawValue == state.appearance) ? .on : .off
        }
    }

    private func installSignalHandlers() {
        for sig in [SIGINT, SIGTERM] {
            signal(sig, SIG_IGN)
            let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            src.setEventHandler { NSApp.terminate(nil) }
            src.resume()
            signalSources.append(src)
        }
    }

    @objc private func cycleGlassAction() { controller?.cyclePreset() }
    @objc private func toggleThemeAction() { controller?.toggleTheme() }
    @objc private func reloadAction() { controller?.reloadPage() }

    @objc private func selectAppearanceAction(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String,
              let a = AtelierAppearance(rawValue: raw) else { return }
        controller?.setAppearance(a)
    }

    @objc private func selectPresetAction(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String,
              let p = AtelierGlassPreset(rawValue: raw) else { return }
        controller?.setPreset(p)
    }
}

let launchCfg = AtelierLaunchConfig.parse(Array(CommandLine.arguments.dropFirst()))
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AtelierAppDelegate(config: launchCfg)
app.delegate = delegate
withExtendedLifetime(delegate) {
    app.run()
}
