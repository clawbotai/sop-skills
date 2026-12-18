"""Git 范围裁剪与开发失败前后的内容指纹。"""

import hashlib
import os
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from .runner import log_live


def _git(directory, *args):
    cmd = ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(directory),
           "-c", "core.quotePath=false", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {' '.join(args)} 超时") from exc
    # --no-index 用 1 表示确有差异。
    if proc.returncode and not (args[:2] == ("diff", "--no-index") and proc.returncode == 1 and proc.stdout):
        detail = proc.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} 失败（{proc.returncode}）{detail}")
    return proc.stdout


def _root(directory):
    return Path(os.fsdecode(_git(directory, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()


def git_snapshot(directory):
    """对 HEAD、暂存对象及所有脏路径的实际内容做指纹。无法核实时禁止接力。"""
    try:
        root = _root(Path(directory).expanduser().resolve())
        digest = hashlib.sha256(_git(root, "rev-parse", "--verify", "HEAD"))
        digest.update(_git(root, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "HEAD"))
        status = _git(root, "status", "--porcelain=v1", "--no-renames", "-z", "--untracked-files=all")
        digest.update(status)
        for record in status.split(b"\0"):
            if not record:
                continue
            path = root / os.fsdecode(record[3:])
            if not path.parent.resolve().is_relative_to(root):
                raise RuntimeError(f"脏路径越过仓库边界 {path}")
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                digest.update(b"deleted")
                continue
            content = hashlib.sha256(str(mode).encode())
            if stat.S_ISLNK(mode):
                content.update(os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(mode):
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        content.update(chunk)
            else:
                raise RuntimeError(f"不能安全读取脏路径 {path}")
            digest.update(content.digest())
        return digest.hexdigest()
    except (OSError, RuntimeError) as exc:
        log_live(f"[sop-dev] Git 快照失败，开发失败时将停止自动切换。{exc}")
        return None


def _validate(directory, value):
    path = Path(value)
    if (not value or str(path).startswith(":") or path.is_absolute() or PureWindowsPath(value).anchor
            or ".." in PureWindowsPath(value).parts or not (directory / path).resolve().is_relative_to(directory)):
        raise ValueError(f"不安全的 Git 范围路径 {value!r}")
    return path


def scoped_diff(directory, scope=None, files=None):
    directory = Path(directory).expanduser().resolve()
    base = _validate(directory, scope.strip()) if scope is not None else Path(".")
    paths = [str(base)]
    if files is not None:
        paths = []
        for item in files.split(","):
            path = _validate(directory, item.strip())
            if not path.is_relative_to(base):
                raise ValueError(f"{path} 超出 --scope 范围 {base}")
            paths.append(str(path))
    options = ["--no-ext-diff", "--no-textconv", "--no-color", "--no-renames"]
    parts = [_git(directory, "diff", *options, "HEAD", "--", *paths)]
    others = _git(directory, "ls-files", "--others", "--exclude-standard", "-z", "--", *paths)
    for name in others.split(b"\0"):
        if not name:
            continue
        rel = os.fsdecode(name)
        file = directory / rel
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 200_000:
            log_live(f"[sop-dev] 跳过未跟踪的链接、非常规文件或大文件 {rel}")
            continue
        parts.append(_git(directory, "diff", "--no-index", *options, "--", os.devnull, rel))
    diff = b"".join(parts)
    if not diff.strip():
        raise ValueError(f"限定范围内没有可审改动（{', '.join(paths)}），已停止")
    return diff, ", ".join(paths)


@contextmanager
def scoped_task(directory, task, scope=None, files=None, auto=True):
    if not auto and scope is None and files is None:
        yield task
        return
    directory = Path(directory).expanduser().resolve()
    root = _root(directory)
    if directory == root and scope is None and files is None:
        yield task
        return

    diff, label = scoped_diff(directory, scope, files)
    if scope is None and files is None:
        label = str(directory.relative_to(root))
    source = os.path.expanduser(task)
    text = Path(source).read_text(encoding="utf-8") if os.path.isfile(source) else task
    with tempfile.TemporaryDirectory(prefix="sop-scoped-") as tmp:
        patch = Path(tmp) / "changes.diff"
        patch.write_bytes(diff)
        wrapped = Path(tmp) / "task.md"
        wrapped.write_text(f"{text.rstrip()}\n\n# 限定变更范围（仅 {label}）\n待审/核对 diff 文件：{patch}\n",
                           encoding="utf-8")
        log_live(f"[sop-dev] 精准 diff 裁剪：仅 {label}（{len(diff)} 字节）")
        yield str(wrapped)
