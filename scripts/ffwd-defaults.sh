#!/usr/bin/env bash
# Назначает FFWD.app дефолтным аудио- и видеоплеером в macOS для всех его UTI и стандартных медиа-типов.
set -euo pipefail

APP="/Applications/FFWD.app"
if [[ ! -d "$APP" ]]; then
    echo "ffwd-defaults: $APP не найден, пропуск" >&2
    exit 0
fi

if ! xcode-select -p >/dev/null 2>&1 || ! xcrun --find swift >/dev/null 2>&1; then
    echo "ffwd-defaults: нет Command Line Tools (swift), пропуск" >&2
    exit 0
fi

# Register FFWD.app before querying UTType.isDeclared so fresh cask installs expose imported UTIs.
LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
[[ -x "$LSREGISTER" ]] && "$LSREGISTER" -f "$APP" >/dev/null 2>&1 || true

swift - "$APP" <<'SWIFT'
import AppKit
import Foundation
import UniformTypeIdentifiers

_ = NSApplication.shared

let appURL = URL(fileURLWithPath: CommandLine.arguments[1]).resolvingSymlinksInPath()
let appPath = appURL.path
let plistURL = appURL.appendingPathComponent("Contents/Info.plist")

// Exclude abstract public.movie and transport-stream UTIs whose primary extensions (.ts, .mts)
// collide with TypeScript source files; concrete video formats are bound explicitly below.
let excludedUTIs: Set<String> = [
    "public.movie",
    "public.mpeg-2-transport-stream",
    "public.avchd-mpeg-2-transport-stream",
]

var utiSet: Set<String> = [
    // Concrete video UTIs macOS otherwise binds directly to QuickTime / TV
    "public.video",
    "public.mpeg",
    "public.mpeg-2-video",
    "public.mpeg-4",
    "com.apple.quicktime-movie",
    "com.apple.m4v-video",
    "public.avi",
    "public.3gpp",
    "public.3gpp2",
    "org.matroska.mkv",
    "org.webmproject.webm",
    "com.adobe.flash.video",
    "com.microsoft.windows-media-wmv",
    "com.microsoft.advanced-systems-format",
    "org.xiph.ogv",
    "org.smpte.mxf",
    // Concrete audio UTIs macOS otherwise binds directly to Music
    "public.audio",
    "public.mp3",
    "public.mpeg-4-audio",
    "com.apple.m4a-audio",
    "public.aac-audio",
    "public.ac3-audio",
    "com.microsoft.waveform-audio",
    "public.aiff-audio",
    "public.aifc-audio",
    "com.apple.coreaudio-format",
    "org.xiph.flac",
    "org.xiph.ogg-audio",
    "org.xiph.opus",
    "org.matroska.mka",
    "com.microsoft.windows-media-wma",
]

if let data = try? Data(contentsOf: plistURL),
   let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
   let docs = plist["CFBundleDocumentTypes"] as? [[String: Any]] {
    for doc in docs {
        for uti in (doc["LSItemContentTypes"] as? [String]) ?? [] {
            utiSet.insert(uti)
        }
    }
}

// Unambiguous media extensions (deliberately excludes .ts/.mts/.m2ts).
let extensions = [
    "mp4", "m4v", "mov", "mpg", "mpeg", "avi", "3gp", "3g2", "mkv", "webm",
    "flv", "wmv", "asf", "ogv", "mxf", "vob", "divx", "rmvb", "dv", "dif",
    "mp3", "mp2", "m4a", "aac", "wav", "w64", "flac", "ogg", "opus",
    "aif", "aiff", "aifc", "wma", "mka", "ac3", "eac3", "ec3", "amr",
    "au", "snd", "ulaw", "caf", "ape", "wv", "tta", "mpc", "dts", "dsf",
]
for ext in extensions {
    if let type = UTType(filenameExtension: ext),
       type.isDeclared,
       type.conforms(to: .audiovisualContent) || type.conforms(to: .audio) || type.conforms(to: .movie) {
        utiSet.insert(type.identifier)
    }
}

utiSet.subtract(excludedUTIs)

let ws = NSWorkspace.shared
let types = utiSet.sorted().compactMap { id -> UTType? in
    guard let t = UTType(id), t.isDeclared else { return nil }
    guard ws.urlsForApplications(toOpen: t).contains(where: { $0.resolvingSymlinksInPath().path == appPath }) else { return nil }
    return t
}

guard !types.isEmpty else {
    FileHandle.standardError.write(Data("ffwd-defaults: LaunchServices не нашёл поддерживаемых медиа-типов для \(appPath)\n".utf8))
    exit(1)
}

let toUpdate = types.filter { ws.urlForApplication(toOpen: $0)?.resolvingSymlinksInPath().path != appPath }
if toUpdate.isEmpty {
    print("ffwd-defaults: FFWD уже назначен для всех \(types.count) медиа-типов")
    exit(0)
}

final class Box: @unchecked Sendable {
    var failed = 0
}
let box = Box()
let sema = DispatchSemaphore(value: 0)

Task.detached {
    for type in toUpdate {
        do {
            try await NSWorkspace.shared.setDefaultApplication(at: appURL, toOpen: type)
        } catch {
            box.failed += 1
            FileHandle.standardError.write(Data("ffwd-defaults: \(type.identifier): \(error.localizedDescription)\n".utf8))
        }
    }
    sema.signal()
}

if sema.wait(timeout: .now() + 120) == .timedOut {
    FileHandle.standardError.write(Data("ffwd-defaults: timed out waiting for LaunchServices\n".utf8))
    exit(1)
}
if box.failed > 0 {
    exit(1)
}
print("ffwd-defaults: FFWD назначен для \(toUpdate.count) медиа-типов (всего \(types.count))")
SWIFT
