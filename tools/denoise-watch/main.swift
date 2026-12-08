import CoreAudio
import Foundation

let home = FileManager.default.homeDirectoryForCurrentUser.path
let lockPath = "\(home)/Library/Caches/denoise-mic.lock"
let logPath = "\(home)/Library/Logs/denoise-mic.log"
let logBig = ((try? FileManager.default.attributesOfItem(atPath: logPath)[.size]) as? Int ?? 0) > 1_000_000
let logFile = FileHandle(fileDescriptor: open(logPath, O_WRONLY | O_APPEND | O_CREAT | (logBig ? O_TRUNC : 0), 0o644),
                         closeOnDealloc: true)

func log(_ s: String) {
    logFile.write("\(Date()) denoise-watch: \(s)\n".data(using: .utf8)!)
}

func prop<T>(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
             _ scope: AudioObjectPropertyScope, _ zero: T) -> [T] {
    var a = AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(obj, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
    var out = [T](repeating: zero, count: Int(size) / MemoryLayout<T>.stride)
    guard out.withUnsafeMutableBytes({ AudioObjectGetPropertyData(obj, &a, 0, nil, &size, $0.baseAddress!) }) == noErr
    else { return [] }
    return Array(out.prefix(Int(size) / MemoryLayout<T>.stride))
}

let system = AudioObjectID(kAudioObjectSystemObject)
let global = kAudioObjectPropertyScopeGlobal

func blackHole() -> AudioObjectID? {
    prop(system, kAudioHardwarePropertyDevices, global, AudioObjectID(0)).first { dev in
        var a = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyDeviceUID, mScope: global,
                                           mElement: kAudioObjectPropertyElementMain)
        var uid: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(dev, &a, 0, nil, &size, &uid) == noErr, let uid else { return false }
        return (uid.takeRetainedValue() as String).hasPrefix("BlackHole2ch")
    }
}

// PID of the running denoise-mic (manual or ours), if any: it holds the lock and writes its PID there.
func lockHolder() -> pid_t? {
    let fd = open(lockPath, O_RDONLY | O_NOFOLLOW)
    guard fd >= 0 else { return nil }
    defer { close(fd) }
    if flock(fd, LOCK_SH | LOCK_NB) == 0 {
        flock(fd, LOCK_UN)
        return nil
    }
    var buf = [UInt8](repeating: 0, count: 16)
    let n = read(fd, &buf, buf.count)
    return n > 0 ? pid_t(String(decoding: buf[..<n], as: UTF8.self)) ?? 0 : 0
}

// CoreAudio lists a device as both input and output of any client touching it, so the
// direction says nothing; denoise-mic is told apart by PID instead.
func someoneReads(_ bh: AudioObjectID, except: pid_t?) -> Bool {
    prop(system, kAudioHardwarePropertyProcessObjectList, global, AudioObjectID(0)).contains { p in
        prop(p, kAudioProcessPropertyIsRunningInput, global, UInt32(0)).first == 1
            && prop(p, kAudioProcessPropertyDevices, kAudioObjectPropertyScopeInput, AudioObjectID(0)).contains(bh)
            && prop(p, kAudioProcessPropertyPID, global, pid_t(0)).first != except
    }
}

var child: Process?
// Kept open for the child's lifetime: if this app dies for any reason, the child sees EOF and exits.
var childStdin: Pipe?
var lastRead = Date.distantPast
var lastStart = Date.distantPast

func start() {
    let p = Process()
    let stdin = Pipe()
    p.executableURL = URL(fileURLWithPath: "\(home)/.local/bin/denoise-mic")
    p.arguments = UserDefaults.standard.stringArray(forKey: "args") ?? []
    var env = ProcessInfo.processInfo.environment
    env["PATH"] = "/opt/homebrew/bin:\(home)/.local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")
    p.environment = env
    p.standardInput = stdin
    p.standardOutput = logFile
    p.standardError = logFile
    lastStart = Date()
    do {
        try p.run()
        child = p
        childStdin = stdin
        log("BlackHole читают, запущен denoise-mic \(p.arguments!.joined(separator: " "))")
    } catch {
        log("не удалось запустить denoise-mic: \(error)")
    }
}

// Never waitUntilExit here: it can hang for good; the next tick reaps the child instead.
func closeStdin() {
    try? childStdin?.fileHandleForWriting.close()
    childStdin = nil
}

func tick() {
    let now = Date()
    let holder = lockHolder()
    let reading = blackHole().map { someoneReads($0, except: holder) } ?? false
    if reading { lastRead = now }
    if let c = child, !c.isRunning {
        log("denoise-mic завершился, код \(c.terminationStatus)")
        closeStdin()
        child = nil
    }
    if child == nil, holder == nil, reading, now.timeIntervalSince(lastStart) >= 5 {
        start()
    } else if let c = child, childStdin != nil, now.timeIntervalSince(lastRead) >= 3 {
        log("BlackHole больше не читают, останавливаю denoise-mic")
        c.terminate()
        closeStdin()
    }
}

let timer = DispatchSource.makeTimerSource(queue: .main)
timer.schedule(deadline: .now(), repeating: 1)
timer.setEventHandler(handler: tick)
timer.resume()

log("старт")
// Not dispatchMain(): with it the main queue hops threads and Process leaks pipes / hangs in waitUntilExit.
RunLoop.main.run()
