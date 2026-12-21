import Darwin
import Foundation

func loginHome() -> String {
    guard let pw = getpwuid(getuid()), let dir = pw.pointee.pw_dir else {
        fputs("rust-cache-prune: cannot resolve login home\n", stderr)
        exit(1)
    }
    let home = String(cString: dir)
    guard home.hasPrefix("/") else {
        fputs("rust-cache-prune: invalid login home\n", stderr)
        exit(1)
    }
    return home
}

let home = loginHome()
let scriptPath = "\(home)/.local/bin/rust-cache-prune"
guard access(scriptPath, R_OK) == 0 else {
    exit(0)
}

let child = Process()
child.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
child.arguments = ["-I", scriptPath] + Array(CommandLine.arguments.dropFirst())

var env = ProcessInfo.processInfo.environment
env["HOME"] = home
env["CARGO_HOME"] = "\(home)/.cargo"
env["RUSTUP_HOME"] = "\(home)/.rustup"
env["PATH"] = "\(home)/.cargo/bin:\(home)/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
child.environment = env
child.standardInput = FileHandle.nullDevice
child.standardOutput = FileHandle.standardOutput
child.standardError = FileHandle.standardError

let stateLock = NSLock()
var childStarted = false
var pendingSignal: Int32 = 0

func forwardSignal(_ sig: Int32) {
    stateLock.lock()
    defer { stateLock.unlock() }
    if childStarted {
        let pid = child.processIdentifier
        if pid > 0 {
            _ = Darwin.kill(pid, sig)
        }
    } else if pendingSignal == 0 {
        pendingSignal = sig
    }
}

signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)
let sigQueue = DispatchQueue(label: "local.dots.rust-cache-prune.signals")
let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: sigQueue)
termSrc.setEventHandler { forwardSignal(SIGTERM) }
termSrc.resume()
let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: sigQueue)
intSrc.setEventHandler { forwardSignal(SIGINT) }
intSrc.resume()

stateLock.lock()
if pendingSignal != 0 {
    let sig = pendingSignal
    stateLock.unlock()
    exit(128 + sig)
}
do {
    try child.run()
    childStarted = true
} catch {
    stateLock.unlock()
    fputs("rust-cache-prune: failed to launch python3: \(error)\n", stderr)
    exit(1)
}
stateLock.unlock()

child.waitUntilExit()
termSrc.cancel()
intSrc.cancel()

if child.terminationReason == .uncaughtSignal {
    exit(128 + child.terminationStatus)
}
exit(child.terminationStatus)
