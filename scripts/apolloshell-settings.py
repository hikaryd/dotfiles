#!/usr/bin/env python3
"""Добавляет в settings.json ApolloShell кнопку системной строки меню и обновляет прежнюю раскладку dots. Код 3: менять нечего."""
import argparse
import json
import os
import sys
import tempfile

BLOCK_ID = "dots-menubar-peek"
BLOCK = {
    "id": BLOCK_ID,
    "name": "Системная строка меню на минуту",
    "command": "echo icon:menubar.rectangle",
    "interval": 86400,
    "symbol": "menubar.rectangle",
    "click": "launchctl kickstart gui/$(id -u)/local.dots.apollo-peek",
}
RADIO_ID = "dots-radio"
RADIO_ICONS = ("showWifi", "showBluetooth")
RADIO = {
    "id": RADIO_ID,
    "name": "Wi-Fi и Bluetooth",
    "command": "cat ~/Library/Caches/local.dots.radio/bar 2>/dev/null || echo icon:wifi",
    "interval": 3,
    "symbol": "wifi",
    "click": "pgrep -xq RadioPanel || { launchctl kickstart gui/$(id -u)/local.dots.radio; sleep 1; }; "
             "notifyutil -p local.dots.radio.toggle",
}
RIFT_ID = "dots-rift-workspaces"
OLD_ORDER = ["dashboardButton", "mediaButton", "spacer", "weather", "cpu", "clock",
             BLOCK_ID, "utilitiesButton", "statusIcons", "power"]
ORDER = ["dashboardButton", "clock", "weather", "mediaButton", "spacer", "cpu",
         BLOCK_ID, "utilitiesButton", "statusIcons", "power"]

parser = argparse.ArgumentParser()
parser.add_argument("path")
parser.add_argument("--check", action="store_true")
parser.add_argument("--enable-updates", action="store_true")
parser.add_argument("--radio", choices=["add", "remove"])
parser.add_argument("--radio-stamp")
args = parser.parse_args()
if args.radio and not args.radio_stamp:
    parser.error("--radio требует --radio-stamp")

with open(args.path, encoding="utf-8") as f:
    settings = json.load(f)
before = json.dumps(settings, sort_keys=True)

layout = settings.get("bar", {}).get("layout")
if not isinstance(layout, list):
    sys.exit("apolloshell-settings: нет bar.layout, кнопка не добавлена")

blocks = settings.setdefault("customBlocks", [])
if not any(b.get("id") == BLOCK_ID for b in blocks):
    blocks.append(BLOCK)
    at = next((i for i, e in enumerate(layout) if e.get("kind") == "utilitiesButton"), len(layout))
    layout.insert(at, {"id": BLOCK_ID, "kind": "custom", "options": {"block": BLOCK_ID}})

layout[:] = [e for e in layout if RIFT_ID not in (e.get("id"), (e.get("options") or {}).get("block"))]
blocks[:] = [b for b in blocks if b.get("id") != RIFT_ID]

# Раскладку, которую пользователь менял сам, не трогаем.
kept = [e for e in layout if e.get("id") != "workspaces"]
if [e.get("id") for e in kept] == OLD_ORDER:
    layout[:] = sorted(kept, key=lambda e: ORDER.index(e["id"]))

has_radio = any(b.get("id") == RADIO_ID for b in blocks)
status = [e for e in layout if e.get("kind") == "statusIcons"]
stamp = None
if args.radio == "remove":
    # Штамп хранит, какие иконки были видны до замены.
    try:
        with open(args.radio_stamp, encoding="utf-8") as f:
            shown = json.load(f)
    except (OSError, ValueError):
        shown = dict.fromkeys(RADIO_ICONS, True) if has_radio else {}
    blocks[:] = [b for b in blocks if b.get("id") != RADIO_ID]
    layout[:] = [e for e in layout if RADIO_ID not in (e.get("id"), (e.get("options") or {}).get("block"))]
    for e in status:
        restored = {k: True for k in RADIO_ICONS if shown.get(k)}
        if restored:
            e["options"] = {**(e.get("options") or {}), **restored}
elif args.radio == "add" and not has_radio and not os.path.exists(args.radio_stamp):
    blocks.append(RADIO)
    at = layout.index(status[0]) if status else len(layout)
    layout.insert(at, {"id": RADIO_ID, "kind": "custom", "options": {"block": RADIO_ID}})
    options = (status[0].get("options") or {}) if status else {}
    stamp = {k: options.get(k, True) for k in RADIO_ICONS}
    for e in status:
        e["options"] = {**(e.get("options") or {}), **dict.fromkeys(RADIO_ICONS, False)}

# Высота выреза; тот же отступ сверху задан в config/rift/config.toml.
appearance = settings.get("appearance") or {}
if appearance.get("barWidth") == 32:
    appearance["barWidth"] = 38

if args.enable_updates:
    settings.setdefault("updates", {}).update(checkAutomatically=True, installAutomatically=True)

if json.dumps(settings, sort_keys=True) == before:
    sys.exit(3)
if args.check:
    sys.exit(0)

path = os.path.realpath(args.path)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise

if stamp is not None:
    with open(args.radio_stamp, "w", encoding="utf-8") as f:
        json.dump(stamp, f)
