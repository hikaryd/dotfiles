#!/usr/bin/env bash
# Назначает Kitab.app дефолтным PDF-вьюером в macOS (не трогая текстовые/кодовые форматы).
set -euo pipefail

APP="/Applications/Kitab.app"
if [[ ! -d "$APP" ]]; then
    echo "kitab-defaults: $APP не найден, пропуск" >&2
    exit 0
fi

LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
[[ -x "$LSREGISTER" ]] && "$LSREGISTER" -f "$APP" >/dev/null 2>&1 || true

if ! xcode-select -p >/dev/null 2>&1 || ! xcrun --find swift >/dev/null 2>&1; then
    echo "kitab-defaults: нет Command Line Tools (swift), пропуск" >&2
    exit 0
fi

swift - "$APP" <<'SWIFT'
import AppKit
import Foundation
import UniformTypeIdentifiers

_ = NSApplication.shared

let appURL = URL(fileURLWithPath: CommandLine.arguments[1]).resolvingSymlinksInPath()
let appPath = appURL.path
let ws = NSWorkspace.shared

guard ws.urlsForApplications(toOpen: .pdf).contains(where: { $0.resolvingSymlinksInPath().path == appPath }) else {
    FileHandle.standardError.write(Data("kitab-defaults: LaunchServices не видит \(appPath) как обработчик PDF\n".utf8))
    exit(1)
}

if ws.urlForApplication(toOpen: .pdf)?.resolvingSymlinksInPath().path == appPath {
    print("kitab-defaults: Kitab уже назначен обработчиком PDF")
    exit(0)
}

final class Box: @unchecked Sendable {
    var failed = false
}
let box = Box()
let sema = DispatchSemaphore(value: 0)

Task.detached {
    do {
        try await NSWorkspace.shared.setDefaultApplication(at: appURL, toOpen: .pdf)
    } catch {
        box.failed = true
        FileHandle.standardError.write(Data("kitab-defaults: com.adobe.pdf: \(error.localizedDescription)\n".utf8))
    }
    sema.signal()
}

if sema.wait(timeout: .now() + 30) == .timedOut {
    FileHandle.standardError.write(Data("kitab-defaults: timed out waiting for LaunchServices\n".utf8))
    exit(1)
}
if box.failed {
    exit(1)
}
print("kitab-defaults: Kitab назначен обработчиком PDF")
SWIFT
