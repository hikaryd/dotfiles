#!/usr/bin/env python3
"""Добавляет в settings.json ApolloShell кнопку системной строки меню. Код 3: менять нечего."""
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

parser = argparse.ArgumentParser()
parser.add_argument("path")
parser.add_argument("--check", action="store_true")
parser.add_argument("--enable-updates", action="store_true")
args = parser.parse_args()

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
