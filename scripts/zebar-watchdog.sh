#!/bin/sh
# Zebar 3.3.1 loses its widgets after sleep or a display change while the process stays alive.
# Kill it when a screen has no bar; the local.dots.zebar agent starts it again.
pid=$(pgrep -x zebar | head -1)
[ -n "$pid" ] || exit 0
state="${TMPDIR:-/tmp}/zebar-watchdog"
verdict=$(/usr/bin/osascript -l JavaScript -e '
ObjC.import("CoreGraphics");
ObjC.import("AppKit");
const session = ObjC.deepUnwrap(ObjC.castRefToObject($.CGSessionCopyCurrentDictionary())) || {};
const shown = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0)));
const screens = [];
for (let i = 0; i < $.NSScreen.screens.count; i++) screens.push($.NSScreen.screens.objectAtIndex(i).frame);
// A native fullscreen Space has no bar by design.
const fullscreen = shown.some(w => w.kCGWindowLayer === 0 &&
  screens.some(s => s.size.width === w.kCGWindowBounds.Width && s.size.height === w.kCGWindowBounds.Height));
// Layer 25 is the bar: above the menu bar. One per screen.
const bars = shown.filter(w => w.kCGWindowOwnerName === "Zebar" && w.kCGWindowLayer === 25).length;
session.CGSSessionScreenIsLocked || $.CGDisplayIsAsleep($.CGMainDisplayID()) || fullscreen ? "idle"
  : bars >= screens.length ? "ok" : "lost"
')
read -r seen status count 2>/dev/null <"$state" || true
[ "$seen" = "$pid" ] || { status=new; count=0; }
case "$verdict" in
ok) echo "$pid ok 0" >"$state" ;;
lost)
    count=$((count + 1))
    # A bar that never came up gets a minute first: it may be starting, or broken beyond a restart.
    if [ "$status" = ok ] || [ "$count" -ge 4 ]; then
        kill -9 "$pid"
    else
        echo "$pid $status $count" >"$state"
    fi
    ;;
esac
exit 0
