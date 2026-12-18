"""流式输出与无进展超时。"""

import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Dict, List, Tuple

# Informational [cast] lines worth forwarding live to stderr during execution.
LIVE_CAST_LINES = re.compile(r"^(已交给|还在等|.*答完了|注意：|护栏已触发)")
PROGRESS_LOG_RE = re.compile(r"进度日志：(.+)$")


def log_live(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_streaming(cmd: List[str], env: Dict[str, str], stall_seconds: float = 0.0) -> Tuple[int, str, str]:
    """Run cast.py, stream key [cast] stderr lines live, and terminate early if progress log stalls."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", env=env, start_new_session=os.name == "posix")
    out_chunks: List[str] = []
    err_chunks: List[str] = []
    progress_log = None
    last_activity = time.monotonic()

    def read_stdout() -> None:
        nonlocal last_activity
        with proc.stdout as stream:
            for line in stream:
                out_chunks.append(line)
                last_activity = time.monotonic()

    def read_stderr() -> None:
        nonlocal progress_log
        with proc.stderr as stream:
            for line in stream:
                err_chunks.append(line)
                stripped = line.strip()
                if stripped.startswith("[cast]"):
                    match = PROGRESS_LOG_RE.search(stripped)
                    if match:
                        progress_log = match.group(1)
                    if LIVE_CAST_LINES.match(stripped[6:].strip()):
                        log_live(f"[sop-dev] {stripped}")

    readers = [threading.Thread(target=fn) for fn in (read_stdout, read_stderr)]
    for thread in readers:
        thread.start()
    last_size = -1
    stalled = False
    try:
        while stall_seconds > 0:
            try:
                proc.wait(timeout=min(5, stall_seconds / 2))
                break
            except subprocess.TimeoutExpired:
                if progress_log:
                    try:
                        size = os.path.getsize(progress_log)
                    except OSError as exc:
                        log_live(f"[sop-dev] 进度日志不可读 {exc}")
                        progress_log = None
                    else:
                        if size != last_size:
                            last_size = size
                            last_activity = time.monotonic()
                if time.monotonic() - last_activity >= stall_seconds:
                    stalled = True
                    log_live(f"[sop-dev] 无进展超时（{stall_seconds:g}s），终止当前尝试")
                    break
        if not stalled:
            proc.wait()
    finally:
        if proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait()
            except ProcessLookupError:
                proc.wait()
        for thread in readers:
            thread.join()

    if stalled:
        err_chunks.append(f"\n[cast] 无进展超时（{stall_seconds:g} 秒内无输出），已停下")
    return 2 if stalled else proc.returncode, "".join(out_chunks), "".join(err_chunks)
