import AppKit
@preconcurrency import ScreenCaptureKit

let prefs = UserDefaults.standard
prefs.register(defaults: [
    "lat": 55.75, "lon": 37.62,
    "maxDim": 0.6,
    "brightRadiation": 300.0,
    "enabled": true,
    "backlight": true, "backlightMin": 60.0, "backlightMax": 100.0,
])

func clamp(_ x: Double) -> Double { min(1, max(0, x)) }

func sunElevation(_ date: Date, lat: Double, lon: Double) -> Double {
    let rad = Double.pi / 180
    let d = date.timeIntervalSince1970 / 86400 - 10957.5
    let g = (357.529 + 0.98560028 * d) * rad
    let l = (280.459 + 0.98564736 * d + 1.915 * sin(g) + 0.020 * sin(2 * g)) * rad
    let e = (23.439 - 0.00000036 * d) * rad
    let ra = atan2(cos(e) * sin(l), cos(l))
    let dec = asin(sin(e) * sin(l))
    let gmst = (18.697374558 + 24.06570982441908 * d).truncatingRemainder(dividingBy: 24)
    let ha = (gmst * 15 + lon) * rad - ra
    let phi = lat * rad
    return asin(sin(phi) * sin(dec) + cos(phi) * cos(dec) * cos(ha)) / rad
}

@MainActor
final class Ambient {
    private var lastRadiation: Double?
    private(set) var ready = false
    private var fetchedAt = Date.distantPast
    private var attemptedAt = Date.distantPast

    var radiation: Double? { Date().timeIntervalSince(fetchedAt) < 7200 ? lastRadiation : nil }

    var darkness: Double {
        if let r = radiation {
            return clamp(1 - r / prefs.double(forKey: "brightRadiation"))
        }
        let elev = sunElevation(Date(), lat: prefs.double(forKey: "lat"), lon: prefs.double(forKey: "lon"))
        return clamp((10 - elev) / 16)
    }

    func refresh() {
        let now = Date()
        guard now.timeIntervalSince(fetchedAt) > 900, now.timeIntervalSince(attemptedAt) > 120 else { return }
        attemptedAt = now
        var url = URLComponents(string: "https://api.open-meteo.com/v1/forecast")!
        url.queryItems = [
            .init(name: "latitude", value: String(prefs.double(forKey: "lat"))),
            .init(name: "longitude", value: String(prefs.double(forKey: "lon"))),
            .init(name: "current", value: "shortwave_radiation"),
        ]
        Task {
            defer { ready = true }
            guard let (data, _) = try? await URLSession.shared.data(from: url.url!),
                  let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let current = json["current"] as? [String: Any],
                  let r = current["shortwave_radiation"] as? Double
            else { return }
            lastRadiation = r
            fetchedAt = Date()
        }
    }
}

func meanLuma(_ pb: CVPixelBuffer) -> Double {
    CVPixelBufferLockBaseAddress(pb, .readOnly)
    defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
    let w = CVPixelBufferGetWidth(pb), h = CVPixelBufferGetHeight(pb), row = CVPixelBufferGetBytesPerRow(pb)
    guard let base = CVPixelBufferGetBaseAddress(pb)?.assumingMemoryBound(to: UInt8.self) else { return 0 }
    var sum = 0.0
    for y in 0..<h {
        for x in 0..<w {
            let o = y * row + x * 4
            sum += 0.0722 * Double(base[o]) + 0.7152 * Double(base[o + 1]) + 0.2126 * Double(base[o + 2])
        }
    }
    return sum / Double(max(1, w * h)) / 255
}

typealias AVCreate = @convention(c) (CFAllocator?, io_service_t) -> Unmanaged<AnyObject>?
typealias AVWrite = @convention(c) (AnyObject, UInt32, UInt32, UnsafeMutableRawPointer, UInt32) -> IOReturn

// DDC/CI brightness through Apple Silicon's private IOAVService, the path m1ddc uses.
final class Backlight: @unchecked Sendable {
    private let queue = DispatchQueue(label: "dimmer.ddc")
    private let create: AVCreate?
    private let write: AVWrite?
    private let read: AVWrite?
    private var services: [AnyObject]?

    init() {
        let iokit = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW)
        create = dlsym(iokit, "IOAVServiceCreateWithService").map { unsafeBitCast($0, to: AVCreate.self) }
        write = dlsym(iokit, "IOAVServiceWriteI2C").map { unsafeBitCast($0, to: AVWrite.self) }
        read = dlsym(iokit, "IOAVServiceReadI2C").map { unsafeBitCast($0, to: AVWrite.self) }
    }

    private func current(_ s: AnyObject) -> Int? {
        guard let write, let read else { return nil }
        var q: [UInt8] = [0x82, 0x01, 0x10, 0]
        q[3] = 0x6E ^ 0x51 ^ q[0] ^ q[1] ^ q[2]
        guard write(s, 0x37, 0x51, &q, 4) == kIOReturnSuccess else { return nil }
        usleep(40_000)
        var r = [UInt8](repeating: 0, count: 11)
        guard read(s, 0x37, 0x51, &r, 11) == kIOReturnSuccess, r[2] == 0x02, r[3] == 0, r[4] == 0x10 else { return nil }
        return Int(r[8]) << 8 | Int(r[9])
    }

    // Monitors silently drop some writes (and all of them while their own menu is open), so read back.
    private func apply(_ s: AnyObject, _ q: inout [UInt8], _ value: Int) -> Bool {
        guard let write else { return false }
        for _ in 0..<4 {
            guard write(s, 0x37, 0x51, &q, 6) == kIOReturnSuccess else { return false }
            usleep(100_000)
            guard let now = current(s) else { return true }
            if now == value { return true }
            usleep(200_000)
        }
        return false
    }

    func set(_ value: Int, done: @escaping @Sendable (Bool) -> Void) {
        queue.async { [self] in
            guard let create else { return done(false) }
            var q: [UInt8] = [0x84, 0x03, 0x10, 0, UInt8(clamping: value), 0]
            q[5] = 0x6E ^ 0x51 ^ q[0] ^ q[1] ^ q[2] ^ q[3] ^ q[4]
            // A cached handle goes stale after reconnect or wake, so look the display up again once.
            for _ in 0..<2 {
                if services == nil { services = find(create) }
                var ok = false
                for s in services! where apply(s, &q, value) { ok = true }
                if ok { return done(true) }
                services = nil
            }
            done(false)
        }
    }

    func reset() { queue.async { [self] in services = nil } }

    private func find(_ create: AVCreate) -> [AnyObject] {
        var it: io_iterator_t = 0
        guard IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("DCPAVServiceProxy"), &it) == KERN_SUCCESS
        else { return [] }
        defer { IOObjectRelease(it) }
        var out: [AnyObject] = []
        while case let s = IOIteratorNext(it), s != 0 {
            defer { IOObjectRelease(s) }
            let loc = IORegistryEntryCreateCFProperty(s, "Location" as CFString, kCFAllocatorDefault, 0)?
                .takeRetainedValue() as? String
            if loc == "External", let a = create(kCFAllocatorDefault, s)?.takeRetainedValue() { out.append(a) }
        }
        return out
    }
}

@MainActor
final class Dimmer: NSObject, NSApplicationDelegate, NSMenuDelegate, SCStreamOutput, SCStreamDelegate {
    let ambient = Ambient()
    let backlight = Backlight()
    var backlightSent = prefs.object(forKey: "backlightLast") as? Int
    var backlightPending = false
    var screensAsleep = false
    var toggles: [String: NSMenuItem] = [:]
    let queue = DispatchQueue(label: "dimmer.frames")
    var item: NSStatusItem!
    var status: NSMenuItem!
    var streams: [CGDirectDisplayID: SCStream] = [:]
    var history: [CGDirectDisplayID: [(Date, Double)]] = [:]
    var luma: [CGDirectDisplayID: Double] = [:]
    var current: [CGDirectDisplayID: Double] = [:]
    var target: [CGDirectDisplayID: Double] = [:]
    var baseline: [CGDirectDisplayID: Gamma] = [:]
    var ticks = 0
    var syncing = false

    func applicationDidFinishLaunching(_: Notification) {
        let me = ProcessInfo.processInfo.processIdentifier
        if NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
            .contains(where: { $0.processIdentifier != me }) {
            exit(0)
        }
        if !CGPreflightScreenCaptureAccess() { CGRequestScreenCaptureAccess() }
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = NSImage(systemSymbolName: "sun.max", accessibilityDescription: "Dimmer")
        let menu = NSMenu()
        menu.delegate = self
        status = menu.addItem(withTitle: "", action: nil, keyEquivalent: "")
        menu.addItem(.separator())
        for (key, title) in [("enabled", "Затемнять белый экран"), ("backlight", "Подсветка монитора по освещённости")] {
            let t = menu.addItem(withTitle: title, action: #selector(flip(_:)), keyEquivalent: "")
            t.target = self
            t.representedObject = key
            toggles[key] = t
        }
        menu.addItem(withTitle: "Выход", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.menu = menu
        updateToggle()
        ticks = 29

        let ws = NSWorkspace.shared.notificationCenter
        ws.addObserver(forName: NSWorkspace.screensDidSleepNotification, object: nil, queue: .main) { _ in
            MainActor.assumeIsolated { self.screensAsleep = true }
        }
        ws.addObserver(forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: .main) { _ in
            MainActor.assumeIsolated { self.screensAsleep = false }
        }
        NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { _ in
            // Mode switches (e.g. HDR on/off) make the monitor reset its own brightness.
            MainActor.assumeIsolated {
                self.backlight.reset()
                self.backlightSent = nil
            }
        }

        Timer.scheduledTimer(withTimeInterval: 1.0 / 30, repeats: true) { _ in
            MainActor.assumeIsolated { self.tick() }
        }
    }

    func applicationWillTerminate(_: Notification) { CGDisplayRestoreColorSyncSettings() }

    func menuWillOpen(_: NSMenu) {
        guard CGPreflightScreenCaptureAccess() else {
            status.title = "Нет доступа к записи экрана: Настройки → Конфиденциальность"
            return
        }
        let dark = Int(ambient.darkness * 100)
        let src = ambient.radiation.map { "\(Int($0)) Вт/м²" } ?? "по солнцу"
        let dim = Int((1 - (current.values.min() ?? 1)) * 100)
        let white = Int((luma.values.max() ?? 0) * 100)
        let light = backlightSent.map { " · подсветка \($0)" } ?? ""
        status.title = "Темно за окном \(dark)% (\(src)) · белизна \(white)% · затемнение \(dim)%\(light)"
    }

    @objc func flip(_ sender: NSMenuItem) {
        guard let key = sender.representedObject as? String else { return }
        prefs.set(!prefs.bool(forKey: key), forKey: key)
        updateToggle()
    }

    func updateToggle() {
        for (key, t) in toggles { t.state = prefs.bool(forKey: key) ? .on : .off }
        item.button?.appearsDisabled = !prefs.bool(forKey: "enabled") && !prefs.bool(forKey: "backlight")
    }

    func updateBacklight(_ dark: Double) {
        guard prefs.bool(forKey: "backlight") else { backlightSent = nil; return }
        // Before the first weather answer the sun fallback would swing the backlight needlessly.
        guard ambient.ready, !screensAsleep, !backlightPending else { return }
        let lo = prefs.double(forKey: "backlightMin"), hi = prefs.double(forKey: "backlightMax")
        let want = Int((clamp((hi - (hi - lo) * dark) / 100) * 100).rounded())
        // Ramp gently and write only while the target moves, so a manual change on the monitor sticks.
        let next = backlightSent.map { $0 + max(-2, min(2, want - $0)) } ?? want
        guard next != backlightSent else { return }
        backlightPending = true
        backlight.set(next) { ok in
            DispatchQueue.main.async {
                MainActor.assumeIsolated {
                    self.backlightPending = false
                    self.backlightSent = ok ? next : nil
                    if ok { prefs.set(next, forKey: "backlightLast") }
                }
            }
        }
    }

    func tick() {
        ticks += 1
        let slow = ticks % 30 == 0
        if slow {
            ambient.refresh()
            updateBacklight(ambient.darkness)
            if !syncing { syncing = true; Task { await syncStreams(); syncing = false } }
        }
        let now = Date()
        let dark = ambient.darkness
        let maxDim = prefs.double(forKey: "maxDim")
        let on = prefs.bool(forKey: "enabled")
        for (id, h) in history {
            // Undim only after 0.15 s of dark frames: window animations yield brief black frames.
            let recent = h.filter { now.timeIntervalSince($0.0) < 0.15 }
            history[id] = recent.isEmpty ? [h.last!] : recent
            let l = history[id]!.map(\.1).max()!
            luma[id] = l
            target[id] = on ? 1 - maxDim * dark * clamp((l - 0.4) / 0.35) : 1
        }
        // Wake and display reconfiguration reset gamma, so reapply while dimmed.
        fade(force: slow)
    }

    func syncStreams() async {
        guard let content = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        else { return }
        let displays = content.displays.filter { CGDisplayIsBuiltin($0.displayID) == 0 }
        let ids = Set(displays.map(\.displayID))
        for (id, s) in streams where !ids.contains(id) {
            drop(id)
            try? await s.stopCapture()
        }
        for display in displays where streams[display.displayID] == nil {
            let cfg = SCStreamConfiguration()
            cfg.width = 96
            cfg.height = max(1, 96 * display.height / max(1, display.width))
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: 10)
            cfg.pixelFormat = kCVPixelFormatType_32BGRA
            cfg.showsCursor = false
            cfg.queueDepth = 3
            let s = SCStream(filter: SCContentFilter(display: display, excludingWindows: []), configuration: cfg, delegate: self)
            guard (try? s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)) != nil else { continue }
            streams[display.displayID] = s
            do { try await s.startCapture() } catch { drop(display.displayID) }
        }
    }

    func drop(_ id: CGDirectDisplayID) {
        streams[id] = nil
        history[id] = nil
        luma[id] = nil
        current[id] = nil
        target[id] = nil
    }

    nonisolated func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen,
              let info = (CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let raw = info[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete,
              let pb = CMSampleBufferGetImageBuffer(sb) else { return }
        let l = meanLuma(pb)
        DispatchQueue.main.async {
            MainActor.assumeIsolated {
                guard let id = self.streams.first(where: { $0.value === stream })?.key else { return }
                let now = Date()
                // No frames arrive while the screen is static, so the previous value held until now.
                if let last = self.history[id]?.indices.last { self.history[id]![last].0 = now }
                self.history[id, default: []].append((now, l))
            }
        }
    }

    nonisolated func stream(_ stream: SCStream, didStopWithError _: Error) {
        DispatchQueue.main.async {
            MainActor.assumeIsolated {
                if let id = self.streams.first(where: { $0.value === stream })?.key { self.drop(id) }
            }
        }
    }

    func fade(force: Bool) {
        var changed = force
        for (id, t) in target {
            let c = current[id] ?? 1
            guard c != t else { continue }
            current[id] = abs(t - c) < 0.003 ? t : c + (t - c) * 0.3
            changed = true
        }
        guard changed else { return }
        if current.values.allSatisfy({ $0 >= 1 }) {
            if !baseline.isEmpty {
                baseline.removeAll()
                CGDisplayRestoreColorSyncSettings()
            }
            return
        }
        for (id, f) in current {
            // Scale the profile/Night Shift table captured before dimming, so the tint survives.
            if baseline[id] == nil { baseline[id] = Gamma(id) }
            baseline[id]!.apply(id, scale: Float(f))
        }
    }
}

struct Gamma {
    var r = [CGGammaValue](repeating: 0, count: 256), g: [CGGammaValue], b: [CGGammaValue]
    var n: UInt32 = 0

    init(_ id: CGDirectDisplayID) {
        g = r
        b = r
        CGGetDisplayTransferByTable(id, 256, &r, &g, &b, &n)
    }

    func apply(_ id: CGDirectDisplayID, scale: Float) {
        CGSetDisplayTransferByTable(id, n, r.map { $0 * scale }, g.map { $0 * scale }, b.map { $0 * scale })
    }
}

MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate = Dimmer()
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
    app.run()
}
