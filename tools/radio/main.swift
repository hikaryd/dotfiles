import AppKit
import CoreBluetooth
import CoreLocation
import CoreWLAN
import IOBluetooth
import SwiftUI

enum Config {
    static let toggleNote = "local.dots.radio.toggle"
    // Отсюда иконку читает блок бара: scripts/apolloshell-settings.py.
    static let barFile = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Caches/local.dots.radio/bar")
    // appearance.barWidth в config/apolloshell/settings.json.
    static let barHeight: CGFloat = 38
    static let width: CGFloat = 320
}

func onMain(_ work: @escaping @MainActor () -> Void) {
    DispatchQueue.main.async { MainActor.assumeIsolated { work() } }
}

func later(_ seconds: Double, _ work: @escaping @MainActor () -> Void) {
    DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { MainActor.assumeIsolated { work() } }
}

struct ToolResult {
    var status: Int32
    var output: Data
}

/// Блокирует поток; только с фоновых очередей.
func runTool(_ path: String, _ args: [String], timeout: TimeInterval) -> ToolResult {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    let pipe = Pipe()
    p.standardOutput = pipe
    p.standardError = FileHandle.nullDevice
    p.standardInput = FileHandle.nullDevice
    guard (try? p.run()) != nil else { return ToolResult(status: -1, output: Data()) }
    let killer = DispatchWorkItem { if p.isRunning { kill(p.processIdentifier, SIGKILL) } }
    DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: killer)
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    killer.cancel()
    return ToolResult(status: p.terminationStatus, output: data)
}

func openSettings(_ pane: String) {
    if let url = URL(string: "x-apple.systempreferences:\(pane)") { NSWorkspace.shared.open(url) }
}

// MARK: - Wi-Fi

enum NetKind: Int {
    case open, personal, enterprise

    // Числа CWSecurity: имена части случаев различаются между SDK.
    private static let personalCodes = [1, 2, 3, 4, 5, 11, 13]
    private static let enterpriseCodes = [6, 7, 8, 9, 10, 12]
    private static let openCodes = [0, 14, 15]

    init(_ net: CWNetwork) {
        func any(_ codes: [Int]) -> Bool {
            codes.compactMap { CWSecurity(rawValue: $0) }.contains { net.supportsSecurity($0) }
        }
        if any(Self.personalCodes) {
            self = .personal
        } else if any(Self.enterpriseCodes) {
            self = .enterprise
        } else {
            self = any(Self.openCodes) ? .open : .personal
        }
    }

    init(_ security: CWSecurity) {
        if Self.openCodes.contains(security.rawValue) {
            self = .open
        } else {
            self = Self.enterpriseCodes.contains(security.rawValue) ? .enterprise : .personal
        }
    }
}

/// Тип защиты входит в id: открытая точка с именем сохранённой сети не должна сойти за неё.
struct Net: Identifiable, Equatable {
    var ssid: String
    var kind: NetKind
    var rssi: Int
    var saved: Bool
    var id: String { Net.id(ssid, kind) }

    static func id(_ ssid: String, _ kind: NetKind) -> String { "\(kind.rawValue):\(ssid)" }
}

struct LinkState: Equatable {
    var present = false
    var on = false
    var ssid: String?
    var kind = NetKind.personal
    var rssi = 0
    var netID: String? { ssid.map { Net.id($0, kind) } }
    var connected: Bool { on && (ssid != nil || rssi != 0) }

    var barIcon: String {
        guard on else { return "wifi.slash" }
        return connected ? "wifi" : "wifi.exclamationmark"
    }
}

enum JoinResult {
    case joined
    case needsPassword(String)
    case failed(String)
}

/// Отменённая работа не должна менять состояние позже, когда пользователь уже выбрал другое.
final class Ticket: @unchecked Sendable {
    private let lock = NSLock()
    private var started = false
    private var cancelled = false

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }

    func start() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        started = !cancelled
        return started
    }

    /// true, если работа уже идёт и поток занят.
    func cancel() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        cancelled = true
        return started
    }
}

/// Очередь с предельным временем ответа, считая ожидание. Зависший вызов прервать нельзя,
/// поэтому после таймаута новая работа идёт в новую очередь.
@MainActor
final class Lane {
    private let label: String
    private var queue: DispatchQueue
    private var stuck = 0

    init(_ label: String) {
        self.label = label
        queue = DispatchQueue(label: label, qos: .userInitiated)
    }

    func run<T>(limit: Double, fallback: T, _ work: @escaping (Ticket) -> T,
                _ done: @escaping @MainActor (T) -> Void) {
        let ticket = Ticket()
        let queue = self.queue
        later(limit) {
            guard !ticket.isCancelled else { return }
            if ticket.cancel() {
                self.stuck += 1
                // Потоки не возвращаются: launchd перезапустит приложение (KeepAlive в swift-app.sh).
                if self.stuck >= 4 { exit(EXIT_FAILURE) }
                if self.queue === queue { self.queue = DispatchQueue(label: self.label, qos: .userInitiated) }
            }
            done(fallback)
        }
        queue.async {
            guard ticket.start() else { return }
            let value = work(ticket)
            onMain {
                guard !ticket.isCancelled else {
                    self.stuck -= 1
                    return
                }
                _ = ticket.cancel()
                done(value)
            }
        }
    }
}

/// Вызовы CoreWLAN ждут airportd, иногда секундами, поэтому главный поток их не делает.
final class WifiEngine: @unchecked Sendable {
    @MainActor private lazy var linkLane = Lane("local.dots.radio.link")
    @MainActor private lazy var scanLane = Lane("local.dots.radio.scan")
    @MainActor private lazy var joinLane = Lane("local.dots.radio.join")
    private let lock = NSLock()
    private var found: [String: [CWNetwork]] = [:]
    private var foundAt = Date.distantPast

    private var iface: CWInterface? { CWWiFiClient.shared().interface() }

    @MainActor func read(_ done: @escaping @MainActor (LinkState?) -> Void) {
        linkLane.run(limit: 5, fallback: nil, { _ in self.state() }, done)
    }

    @MainActor func setPower(_ on: Bool, _ done: @escaping @MainActor (String?) -> Void) {
        linkLane.run(limit: 10, fallback: "Wi-Fi не ответил", { _ in
            do {
                try self.iface?.setPower(on)
                return nil
            } catch let e {
                return e.localizedDescription
            }
        }, done)
    }

    @MainActor func cached(_ done: @escaping @MainActor ([Net]) -> Void) {
        linkLane.run(limit: 5, fallback: [], { _ in
            guard let iface = self.iface, let nets = iface.cachedScanResults() else { return [] }
            return self.digest(nets, iface, fresh: false)
        }, done)
    }

    @MainActor func scan(_ done: @escaping @MainActor ([Net]) -> Void) {
        scanLane.run(limit: 20, fallback: [], { _ in
            guard let iface = self.iface, let nets = try? iface.scanForNetworks(withName: nil) else { return [] }
            return self.digest(nets, iface, fresh: true)
        }, done)
    }

    @MainActor func join(_ net: Net, password: String?, _ done: @escaping @MainActor (JoinResult) -> Void) {
        joinLane.run(limit: 60, fallback: .failed("Wi-Fi не ответил"), { self.associate(net, password, $0) }, done)
    }

    private func state() -> LinkState {
        guard let iface else { return LinkState() }
        return LinkState(present: true, on: iface.powerOn(), ssid: iface.ssid(),
                         kind: NetKind(iface.security()), rssi: iface.rssiValue())
    }

    private func profiles(_ iface: CWInterface) -> [CWNetworkProfile] {
        iface.configuration()?.networkProfiles.array as? [CWNetworkProfile] ?? []
    }

    private func digest(_ nets: Set<CWNetwork>, _ iface: CWInterface, fresh: Bool) -> [Net] {
        var groups: [String: [CWNetwork]] = [:]
        for net in nets {
            guard let ssid = net.ssid, !ssid.isEmpty else { continue }
            groups[Net.id(ssid, NetKind(net)), default: []].append(net)
        }
        if fresh {
            lock.lock()
            found = groups
            foundAt = Date()
            lock.unlock()
        }
        let saved = Set(profiles(iface).compactMap { p in p.ssid.map { Net.id($0, NetKind(p.security)) } })
        return groups.compactMap { id, members in
            guard let best = members.max(by: { $0.rssiValue < $1.rssiValue }), let ssid = best.ssid else { return nil }
            return Net(ssid: ssid, kind: NetKind(best), rssi: best.rssiValue, saved: saved.contains(id))
        }
    }

    private func strongest(_ net: Net, _ iface: CWInterface) -> CWNetwork? {
        lock.lock()
        var members = Date().timeIntervalSince(foundAt) < 20 ? found[net.id] ?? [] : []
        lock.unlock()
        if members.isEmpty, let nets = try? iface.scanForNetworks(withName: net.ssid) {
            members = nets.filter { $0.ssid == net.ssid && NetKind($0) == net.kind }
        }
        return members.max { $0.rssiValue < $1.rssiValue }
    }

    /// networksetup ищет только по имени, поэтому рядом с открытым двойником его запускать нельзя.
    private func onlySecured(_ net: Net, _ iface: CWInterface) -> Bool {
        guard let nets = try? iface.scanForNetworks(withName: net.ssid) else { return false }
        let kinds = nets.filter { $0.ssid == net.ssid }.map { NetKind($0) }
        return !kinds.isEmpty && kinds.allSatisfy { $0 == net.kind }
    }

    private func associate(_ net: Net, _ password: String?, _ ticket: Ticket) -> JoinResult {
        let late = JoinResult.failed("Wi-Fi не ответил")
        guard let iface, iface.powerOn() else { return .failed("Wi-Fi выключен") }
        guard let target = strongest(net, iface) else { return .failed("Сеть не найдена") }
        if ticket.isCancelled { return late }

        if net.saved, password == nil, net.kind != .open {
            if net.kind == .personal,
               let profile = profiles(iface).first(where: { $0.ssid == net.ssid && NetKind($0.security) == .personal }) {
                var accepted = joinWithStoredPassword(iface, target, profile)
                if accepted == false {
                    // Сразу после открытия панели airportd бывает занят поиском сетей.
                    usleep(1_500_000)
                    if ticket.isCancelled { return late }
                    accepted = joinWithStoredPassword(iface, target, profile)
                }
                if accepted == true, arrived(iface, net, within: 8) { return .joined }
            }
            if let name = iface.interfaceName, onlySecured(net, iface) {
                if ticket.isCancelled { return late }
                _ = runTool("/usr/sbin/networksetup", ["-setairportnetwork", name, net.ssid], timeout: 15)
                if arrived(iface, net, within: 3) { return .joined }
                if !ticket.isCancelled, iface.ssid() == net.ssid, NetKind(iface.security()) == .open {
                    iface.disassociate()
                    return .failed("Рядом открытая сеть с тем же именем")
                }
            }
            return net.kind == .personal
                ? .needsPassword("Сохранённый пароль не сработал")
                : .failed("Не вышло. Подключитесь через настройки")
        }

        var code = 0
        for attempt in 0..<2 {
            if attempt > 0 { usleep(1_500_000) }
            if ticket.isCancelled { return late }
            do {
                try iface.associate(to: target, password: password)
                return arrived(iface, net, within: 8) ? .joined : .failed("Сеть не ответила")
            } catch let e {
                code = (e as NSError).code
                // challengeFailure, invalidPMK, supplicantTimeout: так выглядит неверный пароль.
                if password != nil, [-3912, -3924, -3925].contains(code) { return .needsPassword("Пароль не подошёл") }
            }
        }
        return .failed("Не подключилось (\(code))")
    }

    private func arrived(_ iface: CWInterface, _ net: Net, within seconds: TimeInterval) -> Bool {
        let end = Date().addingTimeInterval(seconds)
        repeat {
            if iface.ssid() == net.ssid, NetKind(iface.security()) == net.kind { return true }
            usleep(200_000)
        } while Date() < end
        return false
    }

    /// Публичный CoreWLAN сохранённый пароль не берёт. Приватный CoreWiFi отдаёт выбор airportd, и пароль
    /// в процесс не попадает. Каждый вызов проверяется: nil значит, что API нет и нужен запасной путь.
    private func joinWithStoredPassword(_ iface: CWInterface, _ network: CWNetwork, _ profile: CWNetworkProfile) -> Bool? {
        guard dlopen("/System/Library/PrivateFrameworks/CoreWiFi.framework/CoreWiFi", RTLD_NOW) != nil,
              let client = privateValue(iface, "corewifi"),
              let scan = object(network, "coreWiFiScanResult"),
              let known = object(profile, "coreWiFiNetworkProfile"),
              let type = NSClassFromString("CWFAssocParameters") as? NSObject.Type
        else { return nil }
        let params = type.init()
        let setScan = Selector(("setScanResult:")), setKnown = Selector(("setKnownNetworkProfile:"))
        let run = Selector(("associateWithParameters:error:"))
        guard params.responds(to: setScan), params.responds(to: setKnown), client.responds(to: run),
              let imp = client.method(for: run)
        else { return nil }
        _ = params.perform(setScan, with: scan)
        _ = params.perform(setKnown, with: known)
        typealias Associate = @convention(c) (AnyObject, Selector, AnyObject, UnsafeMutableRawPointer?) -> Bool
        return unsafeBitCast(imp, to: Associate.self)(client, run, params, nil)
    }

    private func object(_ owner: NSObject, _ name: String) -> NSObject? {
        let selector = Selector((name))
        guard owner.responds(to: selector) else { return nil }
        return owner.perform(selector)?.takeUnretainedValue() as? NSObject
    }

    // value(forKey:) без такого ключа бросает исключение ObjC, а Swift его не ловит.
    private func privateValue(_ owner: NSObject, _ key: String) -> NSObject? {
        let type: AnyClass? = object_getClass(owner)
        guard owner.responds(to: Selector((key)))
            || class_getInstanceVariable(type, "_" + key) != nil
            || class_getInstanceVariable(type, key) != nil
        else { return nil }
        return owner.value(forKey: key) as? NSObject
    }
}

@MainActor
final class WifiModel: NSObject, ObservableObject, CWEventDelegate, CLLocationManagerDelegate {
    struct Failure: Equatable {
        var id: String
        var text: String
    }

    @Published private(set) var link = LinkState()
    @Published private(set) var nets: [Net] = []
    @Published private(set) var scanning = false
    @Published private(set) var powerTarget: Bool?
    @Published private(set) var powerError: String?
    @Published private(set) var joining: String?
    @Published private(set) var failure: Failure?
    @Published private(set) var located = false
    @Published var asking: String?

    private let engine = WifiEngine()
    private let eventLane = Lane("local.dots.radio.events")
    private let location = CLLocationManager()
    private var visible = false
    private var resort = true
    private var scanTimer: Timer?
    private var barIcon: String?

    var isOn: Bool { powerTarget ?? link.on }

    var rows: [Net] {
        guard let ssid = link.ssid, !nets.contains(where: { $0.id == link.netID }) else { return nets }
        return [Net(ssid: ssid, kind: link.kind, rssi: link.rssi, saved: true)] + nets
    }

    func start() {
        location.delegate = self
        subscribe()
        refresh()
        let timer = Timer(timeInterval: 30, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.refresh() }
        }
        timer.tolerance = 5
        RunLoop.main.add(timer, forMode: .common)
    }

    func open() {
        visible = true
        resort = true
        failure = nil
        powerError = nil
        askLocation()
        refresh()
        engine.cached { [weak self] in self?.apply($0) }
        scan()
        let timer = Timer(timeInterval: 12, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.scan() }
        }
        RunLoop.main.add(timer, forMode: .common)
        scanTimer?.invalidate()
        scanTimer = timer
    }

    func close() {
        visible = false
        asking = nil
        scanTimer?.invalidate()
        scanTimer = nil
    }

    func setPower(_ on: Bool) {
        guard powerTarget == nil, on != link.on else { return }
        powerTarget = on
        powerError = nil
        engine.setPower(on) { [weak self] error in
            self?.powerError = error
            self?.engine.read { state in
                self?.powerTarget = nil
                self?.accept(state)
                if on { self?.scan() }
            }
        }
    }

    func tap(_ net: Net) {
        guard joining == nil, net.id != link.netID else { return }
        if asking == net.id {
            asking = nil
        } else if net.saved || net.kind == .open {
            join(net, password: nil)
        } else if net.kind == .enterprise {
            openSettings("com.apple.wifi-settings-extension")
        } else {
            failure = nil
            asking = net.id
        }
    }

    func join(_ net: Net, password: String?) {
        guard joining == nil else { return }
        joining = net.id
        failure = nil
        asking = nil
        engine.join(net, password: password) { [weak self] result in
            guard let self else { return }
            self.joining = nil
            switch result {
            case .joined:
                break
            case .needsPassword(let text):
                self.failure = Failure(id: net.id, text: text)
                if self.visible { self.asking = net.id }
            case .failed(let text):
                self.failure = Failure(id: net.id, text: text)
            }
            self.refresh()
        }
    }

    func askLocation() {
        if location.authorizationStatus == .notDetermined { location.requestWhenInUseAuthorization() }
    }

    func refresh() {
        engine.read { [weak self] in self?.accept($0) }
    }

    private func accept(_ state: LinkState?) {
        guard let state else { return }
        if state != link { link = state }
        if !state.on, powerTarget != true, !nets.isEmpty { nets = [] }
        writeBar(state.barIcon)
    }

    private func scan() {
        guard visible, link.on || powerTarget == true, !scanning, joining == nil else { return }
        scanning = true
        engine.scan { [weak self] in
            self?.scanning = false
            self?.apply($0)
        }
    }

    /// Пока панель открыта, строки не переставляются: иначе клик попадёт не в ту сеть.
    private func apply(_ fresh: [Net]) {
        guard !fresh.isEmpty, link.on else { return }
        let current = link.netID
        let sorted = fresh.sorted { a, b in
            if (a.id == current) != (b.id == current) { return a.id == current }
            if a.saved != b.saved { return a.saved }
            return a.rssi != b.rssi ? a.rssi > b.rssi : a.ssid < b.ssid
        }
        if resort || nets.isEmpty {
            resort = false
            nets = sorted
            return
        }
        let byID = Dictionary(uniqueKeysWithValues: fresh.map { ($0.id, $0) })
        let known = Set(nets.map(\.id))
        nets = nets.map { byID[$0.id] ?? $0 } + sorted.filter { !known.contains($0.id) }
    }

    private func writeBar(_ icon: String) {
        guard icon != barIcon else { return }
        do {
            try FileManager.default.createDirectory(at: Config.barFile.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try Data("icon:\(icon)\n".utf8).write(to: Config.barFile, options: .atomic)
            barIcon = icon
        } catch {
            NSLog("radio: иконка бара не записана: %@", error.localizedDescription)
        }
    }

    private func subscribe() {
        eventLane.run(limit: 10, fallback: false, { _ -> Bool in
            let client = CWWiFiClient.shared()
            client.delegate = self
            for event: CWEventType in [.powerDidChange, .ssidDidChange, .linkDidChange] {
                try? client.startMonitoringEvent(with: event)
            }
            return true
        }, { _ in })
    }

    nonisolated private func changed() {
        onMain { self.refresh() }
    }

    nonisolated func powerStateDidChangeForWiFiInterface(withName interfaceName: String) { changed() }
    nonisolated func ssidDidChangeForWiFiInterface(withName interfaceName: String) { changed() }
    nonisolated func linkDidChangeForWiFiInterface(withName interfaceName: String) { changed() }
    nonisolated func clientConnectionInvalidated() {
        later(2) {
            self.subscribe()
            self.refresh()
        }
    }

    nonisolated func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        // authorizedWhenInUse на macOS недоступен по имени, но его код (4) система вернуть может.
        let ok = manager.authorizationStatus.rawValue >= 3
        onMain {
            self.located = ok
            self.askLocation()
            guard ok else { return }
            self.refresh()
            self.resort = true
            self.scan()
        }
    }
}

// MARK: - Bluetooth

/// IOBluetooth отвечает синхронно и может зависнуть, поэтому с ним работает только отдельный процесс с таймаутом.
func bluetoothHelper(_ args: [String]) -> Int32 {
    func settled(_ seconds: TimeInterval, _ ready: () -> Bool) -> Bool {
        let end = Date().addingTimeInterval(seconds)
        while Date() < end {
            if ready() { return true }
            RunLoop.current.run(until: Date().addingTimeInterval(0.1))
        }
        return ready()
    }

    if args == ["list"] {
        var devices: [Device] = []
        for d in IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] ?? [] {
            guard let address = d.addressString, !devices.contains(where: { $0.id == address }) else { continue }
            let name = d.nameOrAddress ?? address
            devices.append(Device(id: address, name: name, symbol: deviceSymbol(d, name), connected: d.isConnected()))
        }
        guard let json = try? JSONEncoder().encode(devices) else { return 1 }
        FileHandle.standardOutput.write(json)
        return 0
    }
    guard args.count == 2 else { return 2 }
    switch args[0] {
    case "power":
        // Публичного переключателя у Apple нет.
        let all = UnsafeMutableRawPointer(bitPattern: -2)
        guard let set = dlsym(all, "IOBluetoothPreferenceSetControllerPowerState"),
              let get = dlsym(all, "IOBluetoothPreferenceGetControllerPowerState") else { return 3 }
        let target: Int32 = args[1] == "on" ? 1 : 0
        typealias Getter = @convention(c) () -> Int32
        typealias Setter = @convention(c) (Int32) -> Void
        let read = unsafeBitCast(get, to: Getter.self)
        unsafeBitCast(set, to: Setter.self)(target)
        return settled(8) { read() == target } ? 0 : 1
    case "connect":
        guard let device = IOBluetoothDevice(addressString: args[1]) else { return 1 }
        if device.isConnected() { return 0 }
        _ = device.openConnection()
        return settled(6) { device.isConnected() } ? 0 : 1
    case "disconnect":
        guard let device = IOBluetoothDevice(addressString: args[1]) else { return 1 }
        _ = device.closeConnection()
        return settled(6) { !device.isConnected() } ? 0 : 1
    default:
        return 2
    }
}

struct Device: Identifiable, Equatable, Codable {
    var id: String
    var name: String
    var symbol: String
    var connected: Bool
}

private func deviceSymbol(_ device: IOBluetoothDevice, _ name: String) -> String {
    if name.contains("AirPods Max") { return "airpodsmax" }
    if name.contains("AirPods Pro") { return "airpodspro" }
    if name.contains("AirPods") { return "airpods" }
    let minor = Int(device.deviceClassMinor)
    switch Int(device.deviceClassMajor) {
    case 1: return "laptopcomputer"
    case 2: return "iphone"
    case 4: return minor == 5 ? "hifispeaker" : "headphones"
    case 5:
        if minor & 0x10 != 0 { return "keyboard" }
        if minor & 0x20 != 0 { return "computermouse" }
        return "gamecontroller"
    default: return "wave.3.right"
    }
}

@MainActor
final class BluetoothModel: NSObject, ObservableObject, CBCentralManagerDelegate {
    @Published private(set) var state = CBManagerState.unknown
    @Published private(set) var devices: [Device] = []
    @Published private(set) var batteries: [String: String] = [:]
    @Published private(set) var powerTarget: Bool?
    @Published private(set) var powerFailed = false
    @Published private(set) var busy: Set<String> = []
    @Published private(set) var failed: Set<String> = []

    private let queue = DispatchQueue(label: "local.dots.radio.bluetooth", qos: .userInitiated, attributes: .concurrent)
    private var central: CBCentralManager?
    private var visible = false
    private var resort = true
    private var readingBatteries = false
    private var listing = false
    private var listAgain = false
    private var timer: Timer?

    var isOn: Bool { powerTarget ?? (state == .poweredOn) }
    var denied: Bool { state == .unauthorized }

    func start() {
        central = CBCentralManager(delegate: self, queue: .main,
                                   options: [CBCentralManagerOptionShowPowerAlertKey: false])
    }

    func open() {
        visible = true
        resort = true
        failed = []
        powerFailed = false
        reload()
        readBatteries()
        let timer = Timer(timeInterval: 3, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.reload(poll: true) }
        }
        RunLoop.main.add(timer, forMode: .common)
        self.timer?.invalidate()
        self.timer = timer
    }

    func close() {
        visible = false
        timer?.invalidate()
        timer = nil
    }

    func setPower(_ on: Bool) {
        guard powerTarget == nil, on != (state == .poweredOn) else { return }
        powerTarget = on
        powerFailed = false
        helper(["power", on ? "on" : "off"]) { [weak self] ok in
            self?.powerFailed = !ok
            // CoreBluetooth сообщает о смене чуть позже; без паузы переключатель мигнёт назад.
            later(ok ? 1 : 0) {
                self?.powerTarget = nil
                self?.reload()
            }
        }
    }

    func tap(_ device: Device) {
        guard !busy.contains(device.id) else { return }
        busy.insert(device.id)
        failed.remove(device.id)
        helper([device.connected ? "disconnect" : "connect", device.id]) { [weak self] ok in
            guard let self else { return }
            self.busy.remove(device.id)
            if !ok { self.failed.insert(device.id) }
            self.reload()
            // Заряд наушники присылают через пару секунд после подключения.
            later(3) { [weak self] in self?.readBatteries() }
        }
    }

    private func helper(_ args: [String], _ done: @escaping @MainActor (Bool) -> Void) {
        guard let me = Bundle.main.executablePath else { return done(false) }
        queue.async {
            let ok = runTool(me, ["--bluetooth"] + args, timeout: 25).status == 0
            onMain { done(ok) }
        }
    }

    private func reload(poll: Bool = false) {
        guard state == .poweredOn else {
            if !devices.isEmpty { devices = [] }
            return
        }
        guard !listing else {
            if !poll { listAgain = true }
            return
        }
        guard let me = Bundle.main.executablePath else { return }
        listing = true
        queue.async {
            let result = runTool(me, ["--bluetooth", "list"], timeout: 8)
            let fresh = result.status == 0 ? (try? JSONDecoder().decode([Device].self, from: result.output)) : nil
            onMain {
                self.listing = false
                // Ответ, начатый до подключения или отключения, уже устарел.
                if self.listAgain {
                    self.listAgain = false
                    self.reload()
                } else if let fresh, self.state == .poweredOn {
                    self.show(fresh)
                }
            }
        }
    }

    private func show(_ list: [Device]) {
        var fresh = list.sorted {
            $0.connected != $1.connected ? $0.connected : $0.name.localizedStandardCompare($1.name) == .orderedAscending
        }
        if !resort, visible {
            let rank = Dictionary(uniqueKeysWithValues: devices.enumerated().map { ($1.id, $0) })
            fresh = fresh.enumerated().sorted {
                (rank[$0.element.id] ?? .max, $0.offset) < (rank[$1.element.id] ?? .max, $1.offset)
            }.map(\.element)
        }
        resort = false
        if fresh != devices { devices = fresh }
    }

    private func readBatteries() {
        guard visible, state == .poweredOn, !readingBatteries else { return }
        readingBatteries = true
        queue.async {
            let out = runTool("/usr/sbin/system_profiler", ["SPBluetoothDataType", "-json"], timeout: 10).output
            let levels = Self.parseBatteries(out)
            onMain {
                self.readingBatteries = false
                self.batteries = levels
            }
        }
    }

    nonisolated static func key(_ address: String) -> String {
        address.lowercased().filter(\.isHexDigit)
    }

    nonisolated private static func parseBatteries(_ data: Data) -> [String: String] {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let entry = (root["SPBluetoothDataType"] as? [[String: Any]])?.first,
              let connected = entry["device_connected"] as? [[String: Any]] else { return [:] }
        var result: [String: String] = [:]
        for case let props as [String: Any] in connected.flatMap(\.values) {
            guard let address = props["device_address"] as? String else { continue }
            let parts = [("", "Main"), ("Л ", "Left"), ("П ", "Right"), ("кейс ", "Case")].compactMap { label, name in
                (props["device_batteryLevel\(name)"] as? String).map { label + $0 }
            }
            if !parts.isEmpty { result[key(address)] = parts.joined(separator: " · ") }
        }
        return result
    }

    nonisolated func centralManagerDidUpdateState(_ central: CBCentralManager) {
        let state = central.state
        onMain {
            self.state = state
            self.reload()
            self.readBatteries()
        }
    }
}

// MARK: - Вид

// Цвета темы config/apolloshell/themes/VesperGlass.css.
enum Palette {
    static let accent = Color(red: 1, green: 0.78, blue: 0.6)
    static let onAccent = Color(red: 0.07, green: 0.063, blue: 0.055)
    static let text = Color(red: 0.94, green: 0.94, blue: 0.95)
    static let secondary = Color(red: 0.65, green: 0.65, blue: 0.7)
    static let danger = Color(red: 1, green: 0.5, blue: 0.5)
    static let hover = Color.white.opacity(0.09)
    static let line = Color.white.opacity(0.08)
}

struct SectionHeader: View {
    let title: String
    var loading = false
    let isOn: Bool
    let enabled: Bool
    let set: (Bool) -> Void

    var body: some View {
        HStack(spacing: 8) {
            Text(title).font(.system(size: 13, weight: .semibold))
            if loading { ProgressView().controlSize(.mini) }
            Spacer()
            Toggle(title, isOn: Binding(get: { isOn }, set: set))
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.small)
                .tint(Palette.accent)
                .disabled(!enabled)
        }
        .padding(.horizontal, 8)
        .frame(height: 28)
    }
}

struct ItemRow<Trailing: View>: View {
    let symbol: String
    var strength: Double = 1
    let title: String
    var subtitle: String?
    var alert = false
    let active: Bool
    let action: () -> Void
    @ViewBuilder let trailing: Trailing
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: symbol, variableValue: strength)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(active ? Palette.onAccent : Palette.text)
                    .frame(width: 26, height: 26)
                    .background(active ? Palette.accent : Palette.hover, in: Circle())
                VStack(alignment: .leading, spacing: 1) {
                    Text(verbatim: title).font(.system(size: 13)).lineLimit(1).truncationMode(.middle)
                    if let subtitle {
                        Text(verbatim: subtitle)
                            .font(.system(size: 11))
                            .foregroundStyle(alert ? Palette.danger : Palette.secondary)
                            .lineLimit(1)
                    }
                }
                Spacer(minLength: 4)
                trailing
            }
            .padding(.horizontal, 8)
            .frame(height: 38)
            .background(hovered ? Palette.hover : .clear, in: RoundedRectangle(cornerRadius: 9))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
    }
}

struct LinkButton: View {
    let title: String
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 12))
                .foregroundStyle(hovered ? Palette.text : Palette.secondary)
                .padding(.horizontal, 8)
                .frame(height: 26)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
    }
}

struct Note: View {
    let text: String
    var alert = false

    var body: some View {
        Text(text)
            .font(.system(size: 12))
            .foregroundStyle(alert ? Palette.danger : Palette.secondary)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
    }
}

struct PasswordField: View {
    let submit: (String) -> Void
    @State private var password = ""
    @FocusState private var focused: Bool

    // Пароль WPA не короче 8 символов, ключ WEP не короче 5.
    private var ready: Bool { password.utf8.count >= 5 }

    var body: some View {
        HStack(spacing: 8) {
            SecureField("Пароль", text: $password)
                .textFieldStyle(.plain)
                .font(.system(size: 13))
                .focused($focused)
                .onSubmit(send)
                .padding(.horizontal, 10)
                .frame(height: 28)
                .background(Palette.hover, in: RoundedRectangle(cornerRadius: 8))
            Button(action: send) {
                Image(systemName: "arrow.right")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(ready ? Palette.onAccent : Palette.secondary)
                    .frame(width: 28, height: 28)
                    .background(ready ? Palette.accent : Palette.hover, in: RoundedRectangle(cornerRadius: 8))
            }
            .buttonStyle(.plain)
            .disabled(!ready)
            .accessibilityLabel("Подключить")
        }
        .padding(.horizontal, 8)
        .padding(.bottom, 6)
        .onAppear { onMain { focused = true } }
    }

    private func send() {
        guard ready else { return }
        submit(password)
        password = ""
    }
}

struct WifiSection: View {
    @ObservedObject var model: WifiModel
    let leave: () -> Void
    @State private var expanded = false
    private let short = 6

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            SectionHeader(title: "Wi-Fi", loading: model.scanning, isOn: model.isOn,
                          enabled: model.link.present && model.powerTarget == nil, set: { model.setPower($0) })
            if let error = model.powerError { Note(text: error, alert: true) }
            if !model.link.present {
                Note(text: "Адаптер Wi-Fi не найден")
            } else if model.isOn {
                list
            }
        }
    }

    @ViewBuilder private var list: some View {
        let rows = model.rows
        if !model.located {
            Note(text: "macOS скрывает имена сетей, пока нет доступа к геолокации.")
            LinkButton(title: "Выдать доступ…") {
                openSettings("com.apple.preference.security?Privacy_LocationServices")
                leave()
            }
        } else if rows.isEmpty {
            Note(text: model.scanning ? "Ищу сети…" : "Сетей рядом нет")
        }
        if expanded, rows.count > 8 {
            ScrollView { VStack(spacing: 2) { ForEach(rows) { row($0) } } }
                .frame(height: 8 * 40)
        } else {
            ForEach(expanded ? rows : Array(rows.prefix(short))) { row($0) }
        }
        if rows.count > short {
            LinkButton(title: expanded ? "Свернуть" : "Ещё \(rows.count - short)") { expanded.toggle() }
        }
    }

    @ViewBuilder private func row(_ net: Net) -> some View {
        let current = net.id == model.link.netID
        let failure = model.failure?.id == net.id && !current ? model.failure?.text : nil
        ItemRow(symbol: "wifi", strength: min(1, max(0.1, Double(net.rssi + 90) / 40)), title: net.ssid,
                subtitle: failure ?? (current ? "Подключено" : net.saved ? "Сохранена" : nil),
                alert: failure != nil, active: current, action: { model.tap(net) }) {
            if model.joining == net.id {
                ProgressView().controlSize(.small)
            } else if net.kind != .open {
                Image(systemName: net.kind == .enterprise ? "building.2" : "lock.fill")
                    .font(.system(size: 10))
                    .foregroundStyle(Palette.secondary)
            }
        }
        if model.asking == net.id {
            PasswordField { model.join(net, password: $0) }
        }
    }
}

struct BluetoothSection: View {
    @ObservedObject var model: BluetoothModel
    let leave: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            SectionHeader(title: "Bluetooth", isOn: model.isOn,
                          enabled: model.powerTarget == nil && [.poweredOn, .poweredOff].contains(model.state),
                          set: { model.setPower($0) })
            if model.powerFailed { Note(text: "Не удалось переключить Bluetooth", alert: true) }
            if model.denied {
                Note(text: "Нет доступа к Bluetooth.")
                LinkButton(title: "Выдать доступ…") {
                    openSettings("com.apple.preference.security?Privacy_Bluetooth")
                    leave()
                }
            } else if model.isOn, model.devices.isEmpty {
                Note(text: "Нет сопряжённых устройств")
            } else if model.isOn {
                if model.devices.count > 6 {
                    ScrollView { VStack(spacing: 2) { ForEach(model.devices) { row($0) } } }
                        .frame(height: 6 * 40)
                } else {
                    ForEach(model.devices) { row($0) }
                }
            }
        }
    }

    private func row(_ device: Device) -> some View {
        let failed = model.failed.contains(device.id)
        let battery = model.batteries[BluetoothModel.key(device.id)]
        return ItemRow(symbol: device.symbol, title: device.name,
                       subtitle: failed ? "Не получилось" : device.connected ? (battery ?? "Подключено") : nil,
                       alert: failed, active: device.connected, action: { model.tap(device) }) {
            if model.busy.contains(device.id) { ProgressView().controlSize(.small) }
        }
    }
}

struct PanelView: View {
    let wifi: WifiModel
    let bluetooth: BluetoothModel
    let leave: () -> Void
    let resize: (CGFloat) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            WifiSection(model: wifi, leave: leave)
            Rectangle().fill(Palette.line).frame(height: 1).padding(.horizontal, 8)
            BluetoothSection(model: bluetooth, leave: leave)
            Rectangle().fill(Palette.line).frame(height: 1).padding(.horizontal, 8)
            HStack(spacing: 0) {
                LinkButton(title: "Настройки Wi-Fi…") {
                    openSettings("com.apple.wifi-settings-extension")
                    leave()
                }
                Spacer()
                LinkButton(title: "Настройки Bluetooth…") {
                    openSettings("com.apple.BluetoothSettings")
                    leave()
                }
            }
        }
        .padding(8)
        .frame(width: Config.width)
        .fixedSize(horizontal: false, vertical: true)
        .background(GeometryReader { g in
            Color.clear
                .onAppear { resize(g.size.height) }
                .onChange(of: g.size.height) { _, height in resize(height) }
        })
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .foregroundStyle(Palette.text)
        .environment(\.colorScheme, .dark)
    }
}

// MARK: - Панель

final class Panel: NSPanel {
    override var canBecomeKey: Bool { true }
}

@MainActor
final class Radio: NSObject, NSApplicationDelegate {
    private let wifi = WifiModel()
    private let bluetooth = BluetoothModel()
    private var panel: Panel?
    private var monitors: [Any] = []
    private var height: CGFloat = 360
    private var top = CGPoint.zero
    private var dismissed: (at: TimeInterval, x: CGFloat)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        wifi.start()
        bluetooth.start()
        listen()
        let center = NSWorkspace.shared.notificationCenter
        center.addObserver(self, selector: #selector(woke), name: NSWorkspace.didWakeNotification, object: nil)
        center.addObserver(self, selector: #selector(close), name: NSWorkspace.activeSpaceDidChangeNotification, object: nil)
    }

    private func listen() {
        CFNotificationCenterAddObserver(
            CFNotificationCenterGetDarwinNotifyCenter(), Unmanaged.passUnretained(self).toOpaque(),
            { _, observer, _, _, _ in
                guard let observer else { return }
                let radio = Unmanaged<Radio>.fromOpaque(observer).takeUnretainedValue()
                onMain { radio.toggle() }
            },
            Config.toggleNote as CFString, nil, .deliverImmediately)
    }

    @objc private func woke() { wifi.refresh() }

    private func toggle() {
        if panel?.isVisible == true { return close() }
        // Нажатие на кнопку бара уже закрыло панель как клик снаружи; открывать её снова не надо.
        if let d = dismissed, ProcessInfo.processInfo.systemUptime - d.at < 1, abs(NSEvent.mouseLocation.x - d.x) < 24 {
            dismissed = nil
            return
        }
        open()
    }

    private func open() {
        let mouse = NSEvent.mouseLocation
        guard let screen = NSScreen.screens.first(where: { NSMouseInRect(mouse, $0.frame, false) }) ?? NSScreen.main
        else { return }
        let x = min(max(mouse.x - Config.width / 2, screen.frame.minX + 8), screen.frame.maxX - Config.width - 8)
        top = CGPoint(x: x, y: screen.frame.maxY - Config.barHeight - 6)
        let panel = self.panel ?? make()
        self.panel = panel
        place()
        wifi.open()
        bluetooth.open()
        panel.makeKeyAndOrderFront(nil)
        watch()
    }

    @objc private func close() {
        guard let panel, panel.isVisible else { return }
        monitors.forEach(NSEvent.removeMonitor)
        monitors = []
        panel.orderOut(nil)
        wifi.close()
        bluetooth.close()
    }

    private func watch() {
        let clicks: NSEvent.EventTypeMask = [.leftMouseDown, .rightMouseDown]
        if let m = NSEvent.addGlobalMonitorForEvents(matching: clicks, handler: { [weak self] _ in
            MainActor.assumeIsolated { self?.clickedOutside() }
        }) { monitors.append(m) }
        if let m = NSEvent.addLocalMonitorForEvents(matching: .keyDown, handler: { [weak self] event in
            guard event.keyCode == 53 else { return event }
            MainActor.assumeIsolated { self?.close() }
            return nil
        }) { monitors.append(m) }
    }

    private func clickedOutside() {
        let mouse = NSEvent.mouseLocation
        if NSScreen.screens.contains(where: {
            NSMouseInRect(mouse, $0.frame, false) && mouse.y >= $0.frame.maxY - Config.barHeight
        }) {
            dismissed = (ProcessInfo.processInfo.systemUptime, mouse.x)
        }
        close()
    }

    private func place() {
        panel?.setFrame(NSRect(x: top.x, y: top.y - height, width: Config.width, height: height), display: true)
    }

    private func make() -> Panel {
        let frame = NSRect(x: 0, y: 0, width: Config.width, height: height)
        let panel = Panel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel],
                          backing: .buffered, defer: false)
        panel.level = .popUpMenu
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.animationBehavior = .utilityWindow
        panel.appearance = NSAppearance(named: .darkAqua)
        panel.title = "Wi-Fi и Bluetooth"

        let glass = NSVisualEffectView(frame: frame)
        glass.material = .hudWindow
        glass.blendingMode = .behindWindow
        glass.state = .active
        glass.maskImage = Self.mask(radius: 16)

        let host = NSHostingView(rootView: PanelView(
            wifi: wifi, bluetooth: bluetooth,
            leave: { [weak self] in self?.close() },
            resize: { [weak self] value in
                onMain {
                    guard let self, value > 0, abs(value - self.height) > 0.5 else { return }
                    self.height = value
                    self.place()
                    self.panel?.invalidateShadow()
                }
            }))
        host.sizingOptions = []
        host.frame = glass.bounds
        host.autoresizingMask = [.width, .height]
        glass.addSubview(host)
        panel.contentView = glass
        return panel
    }

    private static func mask(radius: CGFloat) -> NSImage {
        let side = radius * 2 + 1
        let image = NSImage(size: NSSize(width: side, height: side), flipped: false) { rect in
            NSColor.black.setFill()
            NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius).fill()
            return true
        }
        image.capInsets = NSEdgeInsets(top: radius, left: radius, bottom: radius, right: radius)
        image.resizingMode = .stretch
        return image
    }
}

if CommandLine.arguments.dropFirst().first == "--bluetooth" {
    exit(bluetoothHelper(Array(CommandLine.arguments.dropFirst(2))))
}

MainActor.assumeIsolated {
    let app = NSApplication.shared
    let delegate = Radio()
    app.delegate = delegate
    app.setActivationPolicy(.accessory)
    app.run()
}
