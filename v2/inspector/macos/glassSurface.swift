import AppKit

/// Material preset for the bounded titlebar appearance control.
/// The work area never uses a material: it paints an opaque ground.
enum AtelierGlassPreset: String, CaseIterable, Sendable {
    case clear
    case regular
    case smoke

    var displayName: String {
        switch self {
        case .clear: "Clear Glass"
        case .regular: "Regular Glass"
        case .smoke: "Smoke Glass"
        }
    }

    var next: AtelierGlassPreset {
        switch self {
        case .clear: .regular
        case .regular: .smoke
        case .smoke: .clear
        }
    }
}

/// Resolved theme. The window, the content container, and the web view all paint its ground.
enum AtelierTheme: String, CaseIterable, Sendable {
    case light
    case dark

    var appearanceName: NSAppearance.Name {
        self == .dark ? .darkAqua : .aqua
    }

    /// 8-bit sRGB ground: #000000 dark, #FFFFFF light.
    var groundRGB: [Int] {
        self == .dark ? [0, 0, 0] : [255, 255, 255]
    }

    var groundColor: NSColor {
        self == .dark
            ? NSColor(srgbRed: 0, green: 0, blue: 0, alpha: 1)
            : NSColor(srgbRed: 1, green: 1, blue: 1, alpha: 1)
    }

    @MainActor
    static var system: AtelierTheme {
        let match = NSApp.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua])
        return match == .darkAqua ? .dark : .light
    }
}

/// The user's choice in the Light / Dark / Auto control. Auto follows the system appearance.
enum AtelierAppearance: String, CaseIterable, Sendable {
    case light
    case dark
    case auto

    var displayName: String {
        switch self {
        case .light: "Light"
        case .dark: "Dark"
        case .auto: "Auto"
        }
    }

    func resolved(system: AtelierTheme) -> AtelierTheme {
        switch self {
        case .light: .light
        case .dark: .dark
        case .auto: system
        }
    }
}

/// Space the native titlebar takes from the web toolbar, in points.
struct AtelierInsets: Codable, Equatable, Sendable {
    var leading: Int
    var trailing: Int
    var top: Int
}

/// State shared with the web app as `window.__atelierGlass`.
struct AtelierGlassState: Codable, Equatable, Sendable {
    let native: Bool
    var preset: String
    var theme: String
    var appearance: String
    var insets: AtelierInsets

    init(preset: AtelierGlassPreset, theme: AtelierTheme, appearance: AtelierAppearance, insets: AtelierInsets) {
        self.native = true
        self.preset = preset.rawValue
        self.theme = theme.rawValue
        self.appearance = appearance.rawValue
        self.insets = insets
    }

    func toJSONString() -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        guard let data = try? encoder.encode(self),
              let text = String(data: data, encoding: .utf8) else {
            return "{\"native\":true}"
        }
        return text
    }
}

@MainActor
final class AtelierGlassWindow: NSWindow {
    private(set) var lastLeftMouseDownEvent: NSEvent?

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .leftMouseDown:
            lastLeftMouseDownEvent = event
        case .leftMouseUp:
            lastLeftMouseDownEvent = nil
        default:
            break
        }
        super.sendEvent(event)
    }

    func startInteractiveDrag() -> Bool {
        if let current = NSApp.currentEvent,
           current.type == .leftMouseDown || current.type == .leftMouseDragged {
            performDrag(with: current)
            return true
        }
        guard (NSEvent.pressedMouseButtons & 1) != 0,
              let dragEvent = lastLeftMouseDownEvent else {
            return false
        }
        performDrag(with: dragEvent)
        return true
    }
}

/// Opaque container under the web view. It paints the theme ground so the
/// desktop never shows through while the page loads or overscrolls.
@MainActor
final class AtelierOpaqueContentView: NSView {
    private var theme: AtelierTheme = .dark

    override var isOpaque: Bool { true }
    override var wantsUpdateLayer: Bool { true }

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.isOpaque = true
        layer?.backgroundColor = theme.groundColor.cgColor
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        wantsLayer = true
        layer?.isOpaque = true
        layer?.backgroundColor = theme.groundColor.cgColor
    }

    override func updateLayer() {
        layer?.backgroundColor = theme.groundColor.cgColor
    }

    func apply(theme next: AtelierTheme) {
        theme = next
        layer?.backgroundColor = next.groundColor.cgColor
        needsDisplay = true
    }
}

/// Which backing the appearance control uses.
enum AtelierControlMaterial: String, Sendable {
    /// `NSGlassEffectView`, macOS 26 and later.
    case liquidGlass
    /// `NSVisualEffectView` with `.withinWindow` blending, macOS 14 to 25.
    case visualEffect
    /// Opaque fill, used when Reduce Transparency is on.
    case solid
}

@MainActor
private final class AppearanceSegmentView: NSView {
    let choice: AtelierAppearance
    let button: NSButton
    private let pill = NSView()

    init(choice: AtelierAppearance, symbolName: String, toolTip: String, target: AnyObject, action: Selector) {
        self.choice = choice
        let config = NSImage.SymbolConfiguration(pointSize: 12.5, weight: .medium)
        let image = NSImage(systemSymbolName: symbolName, accessibilityDescription: choice.displayName)?
            .withSymbolConfiguration(config) ?? NSImage()
        image.isTemplate = true
        self.button = NSButton(image: image, target: target, action: action)
        super.init(frame: .zero)

        translatesAutoresizingMaskIntoConstraints = false

        pill.wantsLayer = true
        pill.layer?.cornerRadius = 10
        pill.layer?.cornerCurve = .continuous
        pill.translatesAutoresizingMaskIntoConstraints = false
        pill.isHidden = true
        addSubview(pill)

        button.isBordered = false
        button.imagePosition = .imageOnly
        button.imageScaling = .scaleNone
        button.setButtonType(.momentaryChange)
        button.toolTip = toolTip
        button.translatesAutoresizingMaskIntoConstraints = false
        button.setAccessibilityLabel(choice.displayName)
        button.setAccessibilityRole(.radioButton)
        addSubview(button)

        NSLayoutConstraint.activate([
            widthAnchor.constraint(equalToConstant: AtelierAppearanceControlView.segmentWidth),
            heightAnchor.constraint(equalToConstant: AtelierAppearanceControlView.controlHeight),

            pill.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 2),
            pill.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -2),
            pill.topAnchor.constraint(equalTo: topAnchor, constant: 4),
            pill.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -4),

            button.leadingAnchor.constraint(equalTo: leadingAnchor),
            button.trailingAnchor.constraint(equalTo: trailingAnchor),
            button.topAnchor.constraint(equalTo: topAnchor),
            button.bottomAnchor.constraint(equalTo: bottomAnchor),
        ])
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("AppearanceSegmentView is built in code")
    }

    func apply(selected: Bool, theme: AtelierTheme) {
        pill.isHidden = !selected
        let fill = theme == .dark
            ? NSColor(srgbRed: 1, green: 1, blue: 1, alpha: 0.20)
            : NSColor(srgbRed: 0, green: 0, blue: 0, alpha: 0.11)
        pill.layer?.backgroundColor = fill.cgColor
        button.contentTintColor = selected ? .labelColor : .secondaryLabelColor
        button.setAccessibilityValue(selected ? 1 : 0)
    }
}

/// Light / Dark / Auto control for the trailing edge of the titlebar.
/// This capsule is the only place the app uses a window material:
/// Liquid Glass on macOS 26 and later, `NSVisualEffectView` below that,
/// and an opaque fill when Reduce Transparency is on.
@MainActor
final class AtelierAppearanceControlView: NSView {
    static let segmentWidth: CGFloat = 32
    static let controlHeight: CGFloat = 28
    static let capsulePadding: CGFloat = 3
    static let trailingMargin: CGFloat = 14
    static let leadingMargin: CGFloat = 10

    static var capsuleWidth: CGFloat {
        (segmentWidth * CGFloat(AtelierAppearance.allCases.count)) + (capsulePadding * 2)
    }

    /// Full width the control takes from the web toolbar, margins included.
    static var occupiedWidth: CGFloat {
        leadingMargin + capsuleWidth + trailingMargin
    }

    var onSelect: ((AtelierAppearance) -> Void)?

    /// Set by a launch flag to exercise the older backings on a newer system.
    var forcedMaterial: AtelierControlMaterial?

    private let capsule = NSView()
    private let contentHost = NSView()
    private let stack = NSStackView()
    private var segments: [AppearanceSegmentView] = []
    private var materialView: NSView?
    private(set) var material: AtelierControlMaterial?
    private var currentPreset: AtelierGlassPreset = .clear

    init() {
        super.init(frame: NSRect(x: 0, y: 0, width: Self.occupiedWidth, height: 52))
        configure()
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("AtelierAppearanceControlView is built in code")
    }

    private func configure() {
        setAccessibilityRole(.radioGroup)
        setAccessibilityLabel("Appearance")

        capsule.translatesAutoresizingMaskIntoConstraints = false
        addSubview(capsule)
        NSLayoutConstraint.activate([
            widthAnchor.constraint(equalToConstant: Self.occupiedWidth),
            capsule.widthAnchor.constraint(equalToConstant: Self.capsuleWidth),
            capsule.heightAnchor.constraint(equalToConstant: Self.controlHeight),
            capsule.centerYAnchor.constraint(equalTo: centerYAnchor),
            capsule.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -Self.trailingMargin),
        ])

        let specs: [(AtelierAppearance, String, String)] = [
            (.light, "sun.max", "Light"),
            (.dark, "moon", "Dark"),
            (.auto, "circle.lefthalf.filled", "Auto: match the system appearance"),
        ]
        for (choice, symbol, tip) in specs {
            let seg = AppearanceSegmentView(
                choice: choice,
                symbolName: symbol,
                toolTip: tip,
                target: self,
                action: #selector(segmentPressed(_:))
            )
            segments.append(seg)
        }

        stack.orientation = .horizontal
        stack.spacing = 0
        stack.alignment = .centerY
        stack.translatesAutoresizingMaskIntoConstraints = false
        for seg in segments { stack.addArrangedSubview(seg) }

        contentHost.frame = NSRect(x: 0, y: 0, width: Self.capsuleWidth, height: Self.controlHeight)
        contentHost.autoresizingMask = [.width, .height]
        contentHost.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: contentHost.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: contentHost.centerYAnchor),
        ])
    }

    /// Presses a segment the way a click does. The smoke test uses it to prove the control reaches the page.
    func press(_ choice: AtelierAppearance) {
        segments.first(where: { $0.choice == choice })?.button.performClick(nil)
    }

    @objc private func segmentPressed(_ sender: NSButton) {
        guard let seg = segments.first(where: { $0.button === sender }) else { return }
        onSelect?(seg.choice)
    }

    var materialName: String {
        switch material {
        case .liquidGlass:
            switch currentPreset {
            case .clear: "liquidGlassClear"
            case .regular: "liquidGlassRegular"
            case .smoke: "liquidGlassSmoke"
            }
        case .visualEffect: "visualEffectWithinWindow"
        case .solid: "solidReduceTransparency"
        case nil: "none"
        }
    }

    func apply(preset: AtelierGlassPreset, theme: AtelierTheme, selected: AtelierAppearance) {
        currentPreset = preset
        appearance = NSAppearance(named: theme.appearanceName)

        let reduceTransparency = NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency
        let wanted: AtelierControlMaterial
        if let forced = forcedMaterial {
            wanted = forced
        } else if reduceTransparency {
            wanted = .solid
        } else if #available(macOS 26.0, *) {
            wanted = .liquidGlass
        } else {
            wanted = .visualEffect
        }
        installMaterial(wanted)
        styleMaterial(preset: preset, theme: theme)

        for seg in segments {
            seg.apply(selected: seg.choice == selected, theme: theme)
        }
    }

    private func installMaterial(_ wanted: AtelierControlMaterial) {
        var resolved = wanted
        if resolved == .liquidGlass {
            if #unavailable(macOS 26.0) { resolved = .visualEffect }
        }
        guard resolved != material || materialView == nil else { return }

        contentHost.removeFromSuperview()
        materialView?.removeFromSuperview()
        materialView = nil

        let backing: NSView
        switch resolved {
        case .liquidGlass:
            if #available(macOS 26.0, *) {
                let glass = NSGlassEffectView(frame: capsule.bounds)
                glass.cornerRadius = Self.controlHeight / 2
                glass.contentView = contentHost
                backing = glass
            } else {
                return
            }
        case .visualEffect:
            let vfx = NSVisualEffectView(frame: capsule.bounds)
            vfx.blendingMode = .withinWindow
            vfx.state = .active
            vfx.isEmphasized = false
            vfx.maskImage = Self.capsuleMask(height: Self.controlHeight)
            contentHost.frame = vfx.bounds
            vfx.addSubview(contentHost)
            backing = vfx
        case .solid:
            let solid = NSView(frame: capsule.bounds)
            solid.wantsLayer = true
            solid.layer?.cornerRadius = Self.controlHeight / 2
            solid.layer?.cornerCurve = .continuous
            solid.layer?.borderWidth = 1
            contentHost.frame = solid.bounds
            solid.addSubview(contentHost)
            backing = solid
        }

        backing.translatesAutoresizingMaskIntoConstraints = false
        capsule.addSubview(backing)
        NSLayoutConstraint.activate([
            backing.leadingAnchor.constraint(equalTo: capsule.leadingAnchor),
            backing.trailingAnchor.constraint(equalTo: capsule.trailingAnchor),
            backing.topAnchor.constraint(equalTo: capsule.topAnchor),
            backing.bottomAnchor.constraint(equalTo: capsule.bottomAnchor),
        ])
        materialView = backing
        material = resolved
    }

    private func styleMaterial(preset: AtelierGlassPreset, theme: AtelierTheme) {
        guard let backing = materialView else { return }
        backing.appearance = NSAppearance(named: theme.appearanceName)

        if #available(macOS 26.0, *), let glass = backing as? NSGlassEffectView {
            switch preset {
            case .clear:
                glass.style = .clear
                glass.tintColor = nil
            case .regular:
                glass.style = .regular
                glass.tintColor = nil
            case .smoke:
                glass.style = .regular
                glass.tintColor = Self.smokeTint(for: theme)
            }
        } else if let vfx = backing as? NSVisualEffectView {
            vfx.material = switch preset {
            case .clear: .popover
            case .regular: .menu
            case .smoke: .hudWindow
            }
        } else {
            backing.layer?.backgroundColor = Self.solidFill(for: theme).cgColor
            backing.layer?.borderColor = Self.solidEdge(for: theme).cgColor
        }
    }

    private static func capsuleMask(height: CGFloat) -> NSImage {
        let radius = height / 2
        let size = NSSize(width: height + 1, height: height)
        let image = NSImage(size: size, flipped: false) { rect in
            NSColor.black.setFill()
            NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius).fill()
            return true
        }
        image.capInsets = NSEdgeInsets(top: radius, left: radius, bottom: radius, right: radius)
        image.resizingMode = .stretch
        return image
    }

    private static func smokeTint(for theme: AtelierTheme) -> NSColor {
        switch theme {
        case .dark: NSColor(srgbRed: 0.02, green: 0.03, blue: 0.05, alpha: 0.44)
        case .light: NSColor(srgbRed: 0.96, green: 0.97, blue: 0.99, alpha: 0.46)
        }
    }

    private static func solidFill(for theme: AtelierTheme) -> NSColor {
        switch theme {
        case .dark: NSColor(srgbRed: 0x1E / 255.0, green: 0x21 / 255.0, blue: 0x27 / 255.0, alpha: 1)
        case .light: NSColor(srgbRed: 1, green: 1, blue: 1, alpha: 1)
        }
    }

    private static func solidEdge(for theme: AtelierTheme) -> NSColor {
        switch theme {
        case .dark: NSColor(srgbRed: 1, green: 1, blue: 1, alpha: 0.30)
        case .light: NSColor(srgbRed: 20 / 255.0, green: 23 / 255.0, blue: 29 / 255.0, alpha: 0.26)
        }
    }
}
