#!/usr/bin/env python3
"""Сливает настройки dots в settings.json Tern, не трогая то, что изменено в самом Tern. Код 3: менять нечего."""
import argparse
import json
import os
import sys
import tempfile

parser = argparse.ArgumentParser()
parser.add_argument("source")
parser.add_argument("target")
parser.add_argument("--force", action="store_true", help="вернуть значения dots поверх изменённых в Tern")
parser.add_argument("--remove", action="store_true", help="убрать значения dots, не изменённые в Tern")
args = parser.parse_args()
target = os.path.realpath(args.target)
applied_path = os.path.join(os.path.dirname(target), ".dots-settings.json")


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        sys.exit(f"tern-settings: в {path} не объект JSON")
    return value


def write(path, value):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


MISSING = object()


kept = []


def merge(current, applied, wanted, path=""):
    """Возвращает значения, которые записал dots: только их можно потом менять и удалять."""
    owned = {}
    for key in {**applied, **wanted}:
        now, was, want = (d.get(key, MISSING) for d in (current, applied, wanted))
        if isinstance(now, dict) and dict in (type(want), type(was)) or now is MISSING and was is MISSING and isinstance(want, dict):
            section = {} if now is MISSING else now
            mine = merge(section, was if isinstance(was, dict) else {}, want if isinstance(want, dict) else {}, f"{path}{key}.")
            if section:
                current[key] = section
            elif now is not MISSING and mine != was:
                del current[key]
            if mine:
                owned[key] = mine
        elif want is MISSING:
            if now == was:
                del current[key]
        elif now is was or now == was and now != want or args.force and now != want:
            current[key] = owned[key] = want
        else:
            if was is not MISSING:
                owned[key] = was
            if now != want and was != want:
                kept.append(path + key)
    return owned


wanted = {} if args.remove else load(args.source)
if not wanted and not args.remove:
    sys.exit(f"tern-settings: нет настроек в {args.source}")
for key in ("shell", "agent_command"):
    value = wanted.get(key)
    if isinstance(value, str) and value.startswith("~/"):
        wanted[key] = os.path.expanduser(value)
settings, applied = load(target), load(applied_path)
before = json.dumps(settings, sort_keys=True)
owned = merge(settings, applied, wanted)
if kept:
    print("tern-settings: оставлены ваши значения (заменить: scripts/tern-install.sh --force-config): " + ", ".join(kept), file=sys.stderr)
changed = json.dumps(settings, sort_keys=True) != before
if changed:
    write(target, settings)
if args.remove:
    if applied:
        os.unlink(applied_path)
elif applied != owned:
    write(applied_path, owned)
sys.exit(0 if changed else 3)
