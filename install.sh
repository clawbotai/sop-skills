#!/usr/bin/env bash
set -euo pipefail

# 只用标准库，预检整个安装计划后才允许写入。
exec python3 -B - "$0" "$@" <<'PY'
import argparse
import datetime
import filecmp
import os
import shutil
import subprocess
import sys
from pathlib import Path

parser = argparse.ArgumentParser(prog="install.sh")
parser.add_argument("--dry-run", action="store_true", help="只显示操作")
parser.add_argument("--force", action="store_true", help="备份并替换冲突项")
args = parser.parse_args(sys.argv[2:])
repo = Path(sys.argv[1]).resolve().parent
home = Path.home()
canonical = home / ".agents/skills"
scenes = home / ".config/agent-cast/scenes"
agents = [home / name / "skills" for name in (
    ".gemini/config", ".codex", ".claude", ".zcode", ".dsh", ".workbuddy", ".codebuddy", "Doubao"
)]
stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S%f")
actions = []
conflicts = []
ignore = shutil.ignore_patterns("scenes", "__pycache__", "*.pyc")


def identical(src, dest):
    if dest.is_symlink():
        return False
    if src.is_file():
        return dest.is_file() and filecmp.cmp(src, dest, shallow=False)
    if not dest.is_dir():
        return False
    names = os.listdir(src)
    expected = set(names) - ignore(src, names)
    return (expected == set(os.listdir(dest)) - {"__pycache__"}
            and all(identical(src / name, dest / name) for name in expected))


def plan(kind, src, dest):
    if kind == "链接":
        same = dest.is_symlink() and (dest.parent / os.readlink(dest)).resolve() == src.parent.resolve() / src.name
    else:
        same = identical(src, dest)
    if same:
        print(f"跳过 {dest}")
        return
    if dest.is_symlink() or dest.exists():
        backup = dest.with_name(f"{dest.name}.bak.{stamp}")
        if not args.force or backup.exists() or backup.is_symlink():
            conflicts.append(dest)
            return
        actions.append(("备份", dest, backup))
    actions.append((kind, src, dest))


for skill in sorted((repo / "skills").iterdir()):
    if not skill.is_dir():
        continue
    target = canonical / skill.name
    plan("同步", skill, target)
    for folder in dict.fromkeys(path.resolve() for path in agents):
        if folder.is_dir() and folder != canonical.resolve():
            plan("链接", target, folder / skill.name)
    for scene in (skill / "scenes").glob("*"):
        plan("场景", scene, scenes / scene.name)

if conflicts:
    for path in conflicts:
        print(f"安装冲突 {path}，请检查后使用 --force 先备份再替换", file=sys.stderr)
    sys.exit(1)

for kind, src, dest in actions:
    print(f"{kind} {src} -> {dest}", flush=True)
    if args.dry_run:
        continue
    dest.parent.mkdir(parents=True, exist_ok=True)
    if kind == "备份":
        src.rename(dest)
    elif kind == "链接":
        dest.symlink_to(src, target_is_directory=True)
    elif src.is_dir():
        shutil.copytree(src, dest, ignore=ignore)
    else:
        shutil.copy2(src, dest)

entry = canonical / "sop-dev/sop_cast.py"
print(f"探查 {entry} probe --save", flush=True)
if not args.dry_run:
    sys.exit(subprocess.call([sys.executable, "-B", str(entry), "probe", "--save"]))
PY
