#!/usr/bin/env bash
set -euo pipefail

# 只用标准库，预检整个安装计划后才允许写入；自动检查并默认安装 agent-cast 依赖。
exec python3 -B - "$0" "$@" <<'PY'
import argparse
import datetime
import filecmp
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_AGENT_CAST_REPO = "https://github.com/KKKKhazix/khazix-skills.git"

parser = argparse.ArgumentParser(prog="install.sh")
parser.add_argument("--dry-run", action="store_true", help="只显示操作")
parser.add_argument("--force", action="store_true", help="备份并替换冲突项")
parser.add_argument("--skip-agent-cast", action="store_true", help="跳过 agent-cast 依赖检查与默认安装")
parser.add_argument("--agent-cast-repo", default=os.environ.get("SOP_AGENT_CAST_REPO", DEFAULT_AGENT_CAST_REPO),
                    help="agent-cast 安装源仓库（默认官方 khazix-skills）")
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


def find_agent_cast():
    for candidate in (
        canonical / "agent-cast/cast.py",
        home / ".gemini/config/skills/agent-cast/cast.py",
        home / ".codex/skills/agent-cast/cast.py",
        home / ".claude/skills/agent-cast/cast.py",
    ):
        if candidate.is_file():
            return candidate
    return None


def ensure_agent_cast():
    """检查 agent-cast 是否已安装；未安装时默认安装，并运行 setup/show 检查。"""
    cast_py = find_agent_cast()
    if cast_py:
        print(f"依赖检查 agent-cast 已安装: {cast_py}", flush=True)
    else:
        target = canonical / "agent-cast"
        print(f"依赖缺失 未检测到 agent-cast，默认从 {args.agent_cast_repo} 安装至 {target}", flush=True)
        if args.dry_run:
            print(f"[dry-run] git clone --depth 1 {args.agent_cast_repo} -> {target}", flush=True)
            print(f"[dry-run] python3 {target / 'cast.py'} setup && show", flush=True)
            return True
        if target.exists() or target.is_symlink():
            if not args.force:
                print(f"安装冲突 {target} 已存在但缺少 cast.py，请检查后使用 --force 备份并重装", file=sys.stderr)
                return False
            backup = target.with_name(f"{target.name}.bak.{stamp}")
            print(f"备份 {target} -> {backup}", flush=True)
            target.rename(backup)
        tmp_dir = Path(tempfile.mkdtemp(prefix="sop-agent-cast-"))
        try:
            clone = subprocess.run(
                ["git", "clone", "--depth", "1", args.agent_cast_repo, str(tmp_dir / "repo")],
                capture_output=True, text=True,
            )
            if clone.returncode != 0:
                print(f"安装 agent-cast 失败：{clone.stderr.strip() or clone.stdout.strip()}", file=sys.stderr)
                return False
            src_dir = tmp_dir / "repo/agent-cast"
            if not (src_dir / "cast.py").is_file():
                src_dir = tmp_dir / "repo"
            if not (src_dir / "cast.py").is_file():
                print(f"安装 agent-cast 失败：仓库中未找到 cast.py", file=sys.stderr)
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src_dir, target, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
            print(f"安装 agent-cast -> {target}", flush=True)
            for folder in dict.fromkeys(path.resolve() for path in agents):
                if folder.is_dir() and folder != canonical.resolve():
                    link = folder / "agent-cast"
                    if not link.exists() and not link.is_symlink():
                        link.symlink_to(target, target_is_directory=True)
                        print(f"链接 {target} -> {link}", flush=True)
            cast_py = target / "cast.py"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if args.dry_run:
        print(f"[dry-run] 检查 agent-cast: python3 {cast_py} show", flush=True)
        return True

    cast_cfg = home / ".config/agent-cast/config.json"
    if not cast_cfg.is_file():
        print(f"初始化 agent-cast: python3 {cast_py} setup", flush=True)
        setup = subprocess.run([sys.executable, "-B", str(cast_py), "setup"], capture_output=True, text=True)
        if setup.returncode != 0:
            print(f"agent-cast setup 失败：{setup.stderr.strip() or setup.stdout.strip()}", file=sys.stderr)
            return False

    check = subprocess.run([sys.executable, "-B", str(cast_py), "show"], capture_output=True, text=True)
    if check.returncode != 0:
        print(f"agent-cast 检查失败：{check.stderr.strip() or check.stdout.strip()}", file=sys.stderr)
        return False
    print("依赖检查 agent-cast 正常可用", flush=True)
    return True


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

if not args.skip_agent_cast:
    if not ensure_agent_cast():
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