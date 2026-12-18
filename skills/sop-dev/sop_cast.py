#!/usr/bin/env python3
"""sop-dev: SOP orchestration wrapper over agent-cast.

Features:
- Stage -> tier pool -> ordered (member, model, provider) routing.
- Real-time stderr progress streaming & stall/idle timeout detection.
- Failure classification solely from agent-cast's exit code & [cast] stderr lines.
- Automatic host-agent detection for review cross-checking.
- Short-term cooldowns for quota/timeout failures (demoted to tail, --no-cooldown to ignore).
- Subdirectory and --files scoped diff wrapper for review/verify in dirty/monorepo workspaces.
- Preserves stdout when agent-cast exit code 3 (read-only guardrail) fires.
- Compliance guard: blocks routing Google/Gemini credentials through third-party ACP wrappers.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
ROUTING_PATH = SCRIPT_DIR / "routing.json"
STATE_DIR = Path(os.path.expanduser("~/.config/sop-dev"))
RUNS_PATH = STATE_DIR / "runs.json"
COOLDOWNS_PATH = STATE_DIR / "cooldowns.json"
INVENTORY_PATH = STATE_DIR / "inventory.json"
POLICY_FILENAME = ".sop-dev.json"

# Informational [cast] lines that must never drive classification.
IGNORED_CAST_LINES = re.compile(r"^(已交给|不要对|.*答完了|追问或复核|已到这个场景的轮数上限|还在等|这个场景要带上改动内容)")
# Informational [cast] lines worth forwarding live to stderr during execution.
LIVE_CAST_LINES = re.compile(r"^(已交给|还在等|.*答完了|注意：|护栏已触发)")
PROGRESS_LOG_RE = re.compile(r"进度日志：(\S+)")

# Third-party ACP/CLI wrappers that must never carry Google/Gemini OAuth traffic.
DEFAULT_BLOCKED_GEMINI_WRAPPERS = {"opencode", "openclaw", "hermes", "pi", "grok"}

STOP = "stop"
MODEL = "model"
QUOTA = "quota"
MEMBER = "member"
UNKNOWN = "unknown"
PRECONDITION = "precondition"


def log_live(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


# ---------------------------------------------------------------- host & availability

def detect_host_member(explicit_me: Optional[str] = None) -> Optional[str]:
    """Detect which agent tool is currently hosting this invocation."""
    if explicit_me:
        return None if explicit_me == "none" else explicit_me
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_CI") or os.environ.get("CODEX_SANDBOX"):
        return "codex"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    return None


def detect_available_members(cast_config_path: Path) -> List[str]:
    """Configured agent-cast members whose executable actually exists."""
    cfg = load_json(cast_config_path, {}) or {}
    available: List[str] = []
    for member_id, info in cfg.get("members", {}).items():
        cmd = info.get("cmd") or []
        if not cmd:
            continue
        exe = os.path.expanduser(cmd[0])
        if (os.path.sep in exe and os.path.exists(exe)) or (os.path.sep not in exe and shutil.which(exe)):
            available.append(member_id)
    return available


# ---------------------------------------------------------------- policy & compliance

def find_project_policy(directory: str) -> Tuple[Optional[Path], Dict[str, Any]]:
    cur = Path(directory).expanduser().resolve()
    for candidate_dir in [cur, *cur.parents]:
        p = candidate_dir / POLICY_FILENAME
        if p.is_file():
            return p, load_json(p, {}) or {}
    return None, {}


def resolve_policy(routing: Dict[str, Any], directory: Optional[str], cli_providers: Optional[str]) -> Dict[str, Any]:
    policy = dict(routing.get("default_policy", {}))
    source = "routing.json:default_policy"
    if directory:
        path, proj = find_project_policy(directory)
        if path:
            policy.update(proj)
            source = str(path)
    if cli_providers:
        policy["allowed_providers"] = [p.strip() for p in cli_providers.split(",") if p.strip()]
        source = "--providers"
    policy["_source"] = source
    return policy


def provider_allowed(provider: str, policy: Dict[str, Any]) -> bool:
    allowed = policy.get("allowed_providers")
    blocked = policy.get("blocked_providers") or []
    if provider in blocked:
        return False
    if allowed:
        return provider in allowed
    return True


def violates_gemini_compliance(member: str, provider: str, model: Optional[str], routing: Dict[str, Any]) -> bool:
    """Block routing Google/Gemini models through third-party ACP wrappers."""
    blocked_wrappers = set(routing.get("blocked_gemini_third_party_members", DEFAULT_BLOCKED_GEMINI_WRAPPERS))
    is_google = provider.lower() in ("google", "gemini", "antigravity") or bool(
        model and re.search(r"gemini|antigravity", model, re.I)
    )
    return is_google and member in blocked_wrappers


# ---------------------------------------------------------------- run records & cooldowns

def load_runs() -> Dict[str, Any]:
    return load_json(RUNS_PATH, {}) or {}


def record_run(directory: str, stage: str, cand: Dict[str, Any]) -> None:
    runs = load_runs()
    key = str(Path(directory).expanduser().resolve())
    runs.setdefault(key, {})[stage] = {
        "member": cand["member"],
        "model": cand["model"],
        "provider": cand["provider"],
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    save_json(RUNS_PATH, runs)


def previous_run(directory: str, stage: str) -> Optional[Dict[str, Any]]:
    key = str(Path(directory).expanduser().resolve())
    return load_runs().get(key, {}).get(stage)


def load_active_cooldowns(now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    now = now if now is not None else time.time()
    raw = load_json(COOLDOWNS_PATH, {}) or {}
    return {k: v for k, v in raw.items() if float(v.get("until", 0)) > now}


def set_cooldown(key: str, minutes: float, reason: str) -> None:
    if minutes <= 0:
        return
    data = load_active_cooldowns()
    until = time.time() + minutes * 60.0
    data[key] = {
        "until": until,
        "until_iso": datetime.datetime.fromtimestamp(until).isoformat(timespec="seconds"),
        "reason": reason,
    }
    save_json(COOLDOWNS_PATH, data)


def clear_cooldown_for(cand: Dict[str, Any]) -> None:
    data = load_active_cooldowns()
    changed = False
    for key in (f"pair:{cand['member']}:{cand['provider']}", f"member:{cand['member']}"):
        if key in data:
            del data[key]
            changed = True
    if changed:
        save_json(COOLDOWNS_PATH, data)


def candidate_cooldown(cand: Dict[str, Any], cooldowns: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return cooldowns.get(f"pair:{cand['member']}:{cand['provider']}") or cooldowns.get(f"member:{cand['member']}")


# ---------------------------------------------------------------- candidates

def build_candidates(
    routing: Dict[str, Any],
    available_members: List[str],
    stage_name: str,
    policy: Dict[str, Any],
    override_member: Optional[str] = None,
    override_tier: Optional[str] = None,
    override_model: Optional[str] = None,
    override_effort: Optional[str] = None,
    avoid_members: Optional[List[str]] = None,
    avoid_providers: Optional[List[str]] = None,
    cooldowns: Optional[Dict[str, Dict[str, Any]]] = None,
    ignore_cooldown: bool = False,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    stages = routing["stages"]
    if stage_name not in stages:
        raise ValueError(f"Unknown stage '{stage_name}'. Valid: {', '.join(stages)}")
    stage = stages[stage_name]
    target_tier = override_tier or stage["tier"]
    prefer = list(stage.get("prefer_members", []))
    if override_member:
        prefer = [override_member] + [m for m in prefer if m != override_member]

    avail = set(available_members)
    notes: List[str] = []
    out: List[Dict[str, Any]] = []
    seen: set = set()
    filtered_by_policy: set = set()
    filtered_by_compliance: set = set()

    def add(entry: Dict[str, Any], tier_tag: str, model: Optional[str] = None, effort: Optional[str] = None) -> None:
        member = entry["member"]
        if avail and member not in avail:
            return
        provider = entry.get("provider", "unknown")
        m = model if model is not None else entry.get("model")
        if violates_gemini_compliance(member, provider, m, routing):
            filtered_by_compliance.add(f"{member}/{provider}/{m or 'default'}")
            return
        if not provider_allowed(provider, policy):
            filtered_by_policy.add(f"{member}/{provider}")
            return
        e = override_effort or effort or entry.get("effort")
        key = (member, m, e)
        if key in seen:
            return
        seen.add(key)
        out.append({"member": member, "model": m, "effort": e, "provider": provider, "tier": tier_tag})

    def pool(tier_name: str) -> None:
        entries = routing["tiers"].get(tier_name, [])
        for pref in prefer:
            for entry in entries:
                if entry["member"] == pref:
                    add(entry, tier_name)
        for entry in entries:
            add(entry, tier_name)

    if override_model:
        primary = override_member or next((m for m in prefer if not avail or m in avail), None)
        if primary:
            provider = next((e.get("provider") for t in routing["tiers"].values() for e in t
                             if e["member"] == primary and e.get("model") == override_model), None)
            if provider is None:
                provider = routing.get("member_default_provider", {}).get(primary, "unknown")
            add({"member": primary, "model": override_model, "provider": provider},
                target_tier, model=override_model,
                effort=override_effort or ("high" if target_tier == "high" else "low"))

    pool(target_tier)
    if target_tier == "high" and stage.get("fallback_to_fast", True):
        pool("fast")

    # Cross-check: push candidates sharing the avoided member/provider to the end.
    avoid_members = sorted({m for m in (avoid_members or []) if m})
    avoid_providers = sorted({p for p in (avoid_providers or []) if p})
    if (avoid_members or avoid_providers) and not override_member:
        keep = [c for c in out if c["member"] not in avoid_members and c["provider"] not in avoid_providers]
        tail = [c for c in out if c not in keep]
        out = keep + tail
        notes.append(f"交叉审查：避开 member={avoid_members or '-'} provider={avoid_providers or '-'}，"
                     f"{len(tail)} 个同源候选已排到最后" + ("（只剩同源候选可用）" if not keep and tail else ""))

    # Cooldown demotion: move recently quota/timeout-failed candidates to the end.
    active_cd = cooldowns if cooldowns is not None else {}
    if active_cd and not ignore_cooldown and not override_member:
        fresh, cooled = [], []
        cooled_labels: List[str] = []
        now = time.time()
        for c in out:
            cd = candidate_cooldown(c, active_cd)
            if cd:
                cooled.append(c)
                rem = max(1, int((float(cd["until"]) - now) / 60))
                label = f"{c['member']}/{c['provider']}({cd.get('reason', 'cooldown')}, 剩{rem}m)"
                if label not in cooled_labels:
                    cooled_labels.append(label)
            else:
                fresh.append(c)
        if cooled:
            out = fresh + cooled
            notes.append("冷却降权（已排到末尾，可加 --no-cooldown 忽略）：" + "、".join(cooled_labels))

    if filtered_by_compliance:
        notes.append(f"合规拦截（禁止经第三方工具复用 Google/Gemini）：{sorted(filtered_by_compliance)}")
    if filtered_by_policy:
        notes.append(f"服务商策略（{policy.get('_source')}）过滤掉：{sorted(filtered_by_policy)}")
    return out, notes


# ---------------------------------------------------------------- scoped diff for subdirectories / --files

def read_task_text(task_arg: str) -> str:
    p = Path(task_arg)
    if p.is_file():
        return p.read_text(encoding="utf-8", errors="replace")
    return task_arg


def prepare_scoped_task(
    directory: str,
    task_arg: str,
    scope_path: Optional[str] = None,
    files_arg: Optional[str] = None,
) -> Tuple[str, List[str], Optional[str]]:
    """Build a scoped .diff when --files, --scope, or a git subdirectory is used so
    agent-cast skips attaching unrelated diffs from dirty/monorepo workspaces."""
    task_text = read_task_text(task_arg)
    if re.search(r"diff --git|^@@ |\.(?:diff|patch)\b", task_text, re.M):
        return task_arg, [], None

    resolved_dir = Path(directory).expanduser().resolve()
    top_proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(resolved_dir), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, timeout=15,
    )
    if top_proc.returncode != 0:
        return task_arg, [], None

    git_root = Path(top_proc.stdout.strip()).resolve()
    is_subdir = resolved_dir != git_root
    file_list = [f.strip() for f in (files_arg or "").split(",") if f.strip()]
    if not file_list and not scope_path and not is_subdir:
        return task_arg, [], None

    pathspecs = file_list if file_list else ([scope_path] if scope_path else ["."])
    git_base = ["git", "--no-optional-locks", "-C", str(resolved_dir), "-c", "core.quotePath=false"]
    tracked_proc = subprocess.run(git_base + ["diff", "HEAD", "--"] + pathspecs,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    parts: List[str] = []
    if tracked_proc.returncode == 0 and tracked_proc.stdout.strip():
        parts.append(tracked_proc.stdout.rstrip())

    untracked_proc = subprocess.run(
        git_base + ["ls-files", "--others", "--exclude-standard", "-z", "--"] + pathspecs,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if untracked_proc.returncode == 0 and untracked_proc.stdout:
        for rel in [x for x in untracked_proc.stdout.split("\0") if x]:
            fpath = resolved_dir / rel
            if not fpath.is_file() or fpath.stat().st_size > 200_000:
                continue
            dproc = subprocess.run(
                git_base + ["diff", "--no-index", "--", "/dev/null", str(fpath)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
            if dproc.stdout.strip():
                parts.append(dproc.stdout.rstrip())

    diff_content = "\n\n".join(parts).strip()
    if not diff_content:
        return task_arg, [], None

    rel_label = ", ".join(file_list) if file_list else (scope_path or str(resolved_dir.relative_to(git_root)))
    fd_diff, diff_path = tempfile.mkstemp(prefix="sop-scoped-", suffix=".diff")
    os.close(fd_diff)
    Path(diff_path).write_text(diff_content + "\n", encoding="utf-8")

    fd_task, task_path = tempfile.mkstemp(prefix="sop-task-", suffix=".md")
    os.close(fd_task)
    wrapped = (
        task_text.rstrip()
        + f"\n\n# 限定变更范围（仅 `{rel_label}`，已排除其他无关改动）\n"
        + f"待审/核对 diff 文件：{diff_path}\n"
    )
    Path(task_path).write_text(wrapped, encoding="utf-8")
    note = f"精准 diff 裁剪：已限定仅包含 `{rel_label}`（{len(diff_content.encode('utf-8'))} 字节），排除其他无关改动"
    return task_path, [diff_path, task_path], note


# ---------------------------------------------------------------- classification

def cast_lines(stderr: str) -> List[str]:
    lines = []
    for raw in stderr.splitlines():
        raw = raw.strip()
        if not raw.startswith("[cast]"):
            continue
        body = raw[len("[cast]"):].strip()
        if IGNORED_CAST_LINES.match(body):
            continue
        lines.append(body)
    return lines


def classify_failure(returncode: int, stderr: str, patterns: Dict[str, List[str]]) -> Tuple[str, str]:
    text = "\n".join(cast_lines(stderr))
    for cls in (STOP, MODEL, QUOTA, MEMBER):
        for pat in patterns.get(cls, []):
            m = re.search(pat, text, re.I)
            if m:
                return cls, m.group(0)
    if returncode == 3:
        return STOP, "只读护栏已触发（exit 3）"
    if returncode == 1:
        return PRECONDITION, (text.splitlines() or ["exit 1"])[0][:160]
    if returncode == 2:
        return UNKNOWN, (text.splitlines() or ["exit 2, no [cast] reason"])[0][:160]
    return STOP, f"unexpected exit code {returncode}"


# ---------------------------------------------------------------- streaming subprocess with stall guard

def run_streaming(cmd: List[str], env: Dict[str, str], stall_seconds: float = 0.0) -> Tuple[int, str, str]:
    """Run cast.py, stream key [cast] stderr lines live, and terminate early if progress log stalls."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, bufsize=1)
    out_chunks: List[str] = []
    err_chunks: List[str] = []
    progress_log: Dict[str, Optional[str]] = {"path": None}
    stalled = {"flag": False}
    done_event = threading.Event()

    def read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            out_chunks.append(line)

    def read_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            err_chunks.append(line)
            stripped = line.strip()
            m_log = PROGRESS_LOG_RE.search(stripped)
            if m_log:
                progress_log["path"] = m_log.group(1)
            if stripped.startswith("[cast]"):
                body = stripped[len("[cast]"):].strip()
                if LIVE_CAST_LINES.match(body):
                    log_live(f"[sop-dev] {stripped}")

    def watch_stall() -> None:
        if stall_seconds <= 0:
            return
        last_activity = time.time()
        last_size = -1
        while not done_event.wait(5.0):
            if proc.poll() is not None:
                return
            p = progress_log["path"]
            if p and os.path.exists(p):
                try:
                    sz = os.path.getsize(p)
                except OSError:
                    sz = last_size
                if sz != last_size:
                    last_size = sz
                    last_activity = time.time()
            if time.time() - last_activity >= stall_seconds:
                stalled["flag"] = True
                log_live(f"[sop-dev] 无进展超时（{int(stall_seconds)}s 内无新输出），终止当前尝试...")
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return

    t_out = threading.Thread(target=read_stdout, daemon=True)
    t_err = threading.Thread(target=read_stderr, daemon=True)
    t_watch = threading.Thread(target=watch_stall, daemon=True)
    t_out.start()
    t_err.start()
    t_watch.start()
    rc = proc.wait()
    done_event.set()
    t_out.join()
    t_err.join()
    t_watch.join()

    err_text = "".join(err_chunks)
    if stalled["flag"]:
        err_text = err_text.rstrip() + f"\n[cast] 无进展超时（{int(stall_seconds)} 秒内无输出），已停下"
        rc = 2
    return rc, "".join(out_chunks), err_text


# ---------------------------------------------------------------- git guard

def git_snapshot(directory: str) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "-C", directory, "status", "--porcelain", "--untracked-files=all"],
                              capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    return proc.stdout if proc.returncode == 0 else None


# ---------------------------------------------------------------- commands

def fmt(c: Dict[str, Any]) -> str:
    return (f"{c['member']} | provider={c['provider']} | model={c['model'] or 'default'} | "
            f"effort={c['effort'] or 'default'} | tier={c['tier']}")


def stage_avoid(args: argparse.Namespace, routing: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    avoid_m = [m.strip() for m in (args.avoid or "").split(",") if m.strip()]
    avoid_p: List[str] = []
    stage = routing["stages"][args.stage]
    src = stage.get("cross_check_against")
    directory = getattr(args, "directory", None)
    if src and not args.to:
        if directory:
            prev = previous_run(directory, src)
            if prev:
                avoid_m.append(prev["member"])
                avoid_p.append(prev["provider"])
        host = detect_host_member(getattr(args, "me", None))
        if host:
            avoid_m.append(host)
            hp = routing.get("member_default_provider", {}).get(host)
            if hp:
                avoid_p.append(hp)
    return avoid_m, avoid_p


def probe_codex_local_models() -> Tuple[List[str], Optional[str]]:
    """Read cached model slugs from ~/.codex/models_cache.json and default model from config.toml."""
    models: List[str] = []
    default_model: Optional[str] = None
    cache_path = Path(os.path.expanduser("~/.codex/models_cache.json"))
    if cache_path.is_file():
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8", errors="replace"))
            items = data.get("models", data) if isinstance(data, dict) else data
            if isinstance(items, list):
                for item in items:
                    slug = item.get("slug") or item.get("id") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                    if slug and slug not in models:
                        models.append(slug)
        except Exception:
            pass
    cfg_path = Path(os.path.expanduser("~/.codex/config.toml"))
    if cfg_path.is_file():
        try:
            m = re.search(r'^\s*model\s*=\s*"([^"]+)"', cfg_path.read_text(encoding="utf-8", errors="replace"), re.M)
            if m:
                default_model = m.group(1).strip()
        except Exception:
            pass
    return models, default_model


def probe_zcode_local_models() -> List[str]:
    """Read configured model IDs from ~/.zcode/v2/provider_config.json (never touches credentials)."""
    models: List[str] = []
    cfg_path = Path(os.path.expanduser("~/.zcode/v2/provider_config.json"))
    if not cfg_path.is_file():
        return models
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        def walk(obj: Any) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if any(s in k.lower() for s in ("key", "token", "secret", "password", "cookie", "auth")):
                        continue
                    if k in ("modelId", "model_id", "defaultModel") and isinstance(v, str) and v.strip():
                        if v.strip() not in models:
                            models.append(v.strip())
                    else:
                        walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item)
        walk(data)
    except Exception:
        pass
    return models


def probe_claude_local_models() -> Optional[str]:
    cfg_path = Path(os.path.expanduser("~/.claude/settings.json"))
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        m = data.get("model")
        return m.strip() if isinstance(m, str) and m.strip() else None
    except Exception:
        return None


def probe_dsh_desktop_models() -> Dict[str, List[str]]:
    """Read model IDs from ~/.dsh/profiles/desktop/cordis.patch.yml (never touches credentials)."""
    patch_path = Path(os.path.expanduser("~/.dsh/profiles/desktop/cordis.patch.yml"))
    if not patch_path.is_file():
        return {}
    text = patch_path.read_text(encoding="utf-8", errors="replace")
    sections: Dict[str, List[str]] = {}
    current_plugin = ""
    current_provider = ""
    for line in text.splitlines():
        m_plug = re.match(r"^\s{2}name:\s*[\"']?([^\"'\n]+)[\"']?", line)
        if m_plug:
            current_plugin = m_plug.group(1).strip()
            current_provider = ""
            continue
        if current_plugin == "@deepseek-ai/dsh-llm-pi-ai":
            m_prov = re.match(r"^\s{6}([A-Za-z0-9_.-]+):\s*$", line)
            if m_prov:
                current_provider = m_prov.group(1)
                continue
            m_id = re.match(r"^\s{10,12}-\s*id:\s*[\"']?([^\"'\n]+)[\"']?", line)
            if m_id and current_provider:
                sections.setdefault("dsh-llm-pi-ai", []).append(f'["{current_provider}","{m_id.group(1).strip()}"]')
        elif current_plugin == "dsh-connect-workbuddy":
            m_id = re.match(r"^\s{10}-\s*id:\s*[\"']?([^\"'\n]+)[\"']?", line)
            if m_id:
                mid = m_id.group(1).strip()
                if mid not in sections.get("dsh-connect-workbuddy", []):
                    sections.setdefault("dsh-connect-workbuddy", []).append(mid)

    # Also collect doubao models referenced in desktop subagent/model-selection config
    for m_db in re.finditer(r"provider:\s*doubao\s*\n\s*model:\s*([^\s\n]+)", text):
        mid = m_db.group(1).strip()
        if mid not in sections.get("doubao", []):
            sections.setdefault("doubao", []).append(mid)

    # Also collect DuMate (dsh-dumate-gateway) cloud models if installed
    dumate_json = Path(os.path.expanduser("~/.dsh/profiles/desktop/node_modules/dsh-dumate-gateway/models.cloud.json"))
    if dumate_json.is_file():
        try:
            ddata = json.loads(dumate_json.read_text(encoding="utf-8", errors="replace"))
            items = ddata if isinstance(ddata, list) else ddata.get("models", ddata.get("data", []))
            for item in items:
                mid = item.get("id") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                if mid and mid not in sections.get("dumate", []):
                    sections.setdefault("dumate", []).append(mid)
        except Exception:
            pass
    return sections


def cmd_probe(args: argparse.Namespace, routing: Dict[str, Any], available: List[str]) -> int:
    """Probe available models and effort levels for all installed agent-cast members."""
    cast_script = os.path.expanduser(routing["cast_script"])
    cooldowns = load_active_cooldowns()
    configured_by_member: Dict[str, List[str]] = {}
    for tier_entries in routing.get("tiers", {}).values():
        for e in tier_entries:
            m = e["member"]
            if e.get("model"):
                configured_by_member.setdefault(m, [])
                if e["model"] not in configured_by_member[m]:
                    configured_by_member[m].append(e["model"])

    report: Dict[str, Any] = {}
    for member in available:
        proc = subprocess.run(
            [sys.executable, cast_script, "models", member],
            capture_output=True, text=True, timeout=30,
        )
        out = (proc.stdout + "\n" + proc.stderr).strip()
        models_line = next((l.split("：", 1)[1].strip() for l in out.splitlines() if l.startswith("模型：")), "")
        efforts_line = next((l.split("：", 1)[1].strip() for l in out.splitlines() if l.startswith("深度：")), "")
        discovered = [x.strip() for x in models_line.split("、") if x.strip()] if models_line else []
        efforts = [x.strip() for x in efforts_line.split("、") if x.strip()] if efforts_line else []
        source = "cast.py models" if discovered else "none"
        default_model: Optional[str] = None

        if member == "codex" and not discovered:
            local_models, default_model = probe_codex_local_models()
            if local_models:
                discovered = local_models
                source = "~/.codex/models_cache.json"
            if not efforts:
                efforts = ["low", "medium", "high", "xhigh"]
        elif member == "zcode" and not discovered:
            local_models = probe_zcode_local_models()
            if local_models:
                discovered = local_models
                source = "~/.zcode/v2/provider_config.json"
        elif member == "claude" and not discovered:
            default_model = probe_claude_local_models()
            if default_model:
                discovered = [default_model]
                source = "~/.claude/settings.json"

        configured = configured_by_member.get(member, [])
        stale = [m for m in configured if discovered and m not in discovered]
        extra = [m for m in discovered if m not in configured]
        member_cds = [k for k in cooldowns if k == f"member:{member}" or k.startswith(f"pair:{member}:")]
        entry: Dict[str, Any] = {
            "source": source,
            "default_model": default_model,
            "discovered_models": discovered,
            "efforts": efforts,
            "configured_in_routing": configured,
            "stale_in_routing": stale,
            "unconfigured_available": extra,
            "active_cooldowns": member_cds,
        }
        if member == "dsh":
            desktop_sections = probe_dsh_desktop_models()
            if desktop_sections:
                entry["desktop_profile_models"] = desktop_sections
        report[member] = entry

    if args.save:
        payload = {
            "probed_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "available_members": available,
            "members": report,
        }
        save_json(INVENTORY_PATH, payload)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    for member, info in report.items():
        cd_tag = f" [冷却中: {', '.join(info['active_cooldowns'])}]" if info["active_cooldowns"] else ""
        print(f"=== {member}{cd_tag} ===")
        if info["discovered_models"]:
            src_tag = f" (来源: {info['source']})" if info["source"] != "cast.py models" else ""
            print(f"  可用模型 ({len(info['discovered_models'])}){src_tag}: {', '.join(info['discovered_models'])}")
            if info.get("default_model"):
                print(f"  当前默认: {info['default_model']}")
            if info["efforts"]:
                print(f"  支持深度: {', '.join(info['efforts'])}")
            if info["stale_in_routing"]:
                print(f"  [警告] routing.json 中已失效模型: {', '.join(info['stale_in_routing'])}")
        else:
            print("  可用模型: 暂未探查到模型清单（沿用 routing.json 或默认模型）")
        if info["configured_in_routing"]:
            print(f"  routing.json 已配: {', '.join(info['configured_in_routing'])}")
        if info.get("desktop_profile_models"):
            for sec, mods in info["desktop_profile_models"].items():
                print(f"  dsh desktop profile ({sec}, {len(mods)}): {', '.join(mods)}")
    if args.save:
        print(f"\n[sop-dev] 已保存本机 CLI 模型清单至 {INVENTORY_PATH}")
    return 0


def cmd_cooldown(args: argparse.Namespace) -> int:
    if args.action == "clear":
        if COOLDOWNS_PATH.exists():
            COOLDOWNS_PATH.unlink()
        print("[sop-dev] 已清除全部冷却状态")
        return 0
    active = load_active_cooldowns()
    if not active:
        print("[sop-dev] 当前没有处于冷却期的候选")
        return 0
    now = time.time()
    for k, v in active.items():
        rem = max(1, int((float(v["until"]) - now) / 60))
        print(f"- {k} | 剩余 {rem} 分钟 (至 {v.get('until_iso')}) | 原因: {v.get('reason')}")
    return 0


def cmd_plan(args: argparse.Namespace, routing: Dict[str, Any], available: List[str]) -> int:
    policy = resolve_policy(routing, args.directory, args.providers)
    avoid_m, avoid_p = stage_avoid(args, routing)
    cooldowns = load_active_cooldowns()
    cands, notes = build_candidates(
        routing, available, args.stage, policy, args.to, args.tier,
        args.model, args.effort, avoid_m, avoid_p,
        cooldowns=cooldowns, ignore_cooldown=args.no_cooldown,
    )
    stage = routing["stages"][args.stage]
    print(f"[sop-dev] stage={args.stage} ({stage['label']}) scene={stage['scene']} available={available}")
    for n in notes:
        print(f"[sop-dev] {n}")
    for i, c in enumerate(cands, 1):
        print(f"  {i}. {fmt(c)}")
    if not cands:
        print("[sop-dev] 没有可用候选（检查服务商策略或成员安装情况）")
        return 2
    return 0


def cmd_run(args: argparse.Namespace, routing: Dict[str, Any], available: List[str]) -> int:
    stage = routing["stages"][args.stage]
    policy = resolve_policy(routing, args.directory, args.providers)
    avoid_m, avoid_p = stage_avoid(args, routing)
    cooldowns = load_active_cooldowns()
    cands, notes = build_candidates(
        routing, available, args.stage, policy, args.to, args.tier,
        args.model, args.effort, avoid_m, avoid_p,
        cooldowns=cooldowns, ignore_cooldown=args.no_cooldown,
    )
    for n in notes:
        log_live(f"[sop-dev] {n}")
    if not cands:
        log_live("[sop-dev] ERROR: 没有可用候选（服务商策略过滤后为空，或成员未安装）")
        return 2

    effective_task = args.task
    temp_files: List[str] = []
    if stage.get("scoped_diff") or args.scope or args.files:
        effective_task, temp_files, diff_note = prepare_scoped_task(args.directory, args.task, args.scope, args.files)
        if diff_note:
            log_live(f"[sop-dev] {diff_note}")

    patterns = routing["failure_patterns"]
    cd_cfg = routing.get("cooldown_minutes", {"quota": 360, "timeout": 30, "member": 60})
    writes = bool(stage.get("writes"))
    minutes = args.timeout or stage.get("timeout_minutes")
    stall_min = args.stall_timeout if args.stall_timeout is not None else stage.get("stall_timeout_minutes", 3)
    simulated = [s.strip() for s in (args.simulate or "").split(",") if s.strip()]
    sim_msgs = routing.get("simulate_messages", {})
    skipped_members: set = set()
    skipped_pairs: set = set()
    trace: List[str] = []
    primary = fmt(cands[0])
    total = len(cands)

    try:
        for idx, cand in enumerate(cands, 1):
            if cand["member"] in skipped_members or (cand["member"], cand["provider"]) in skipped_pairs:
                continue
            cmd = [sys.executable, os.path.expanduser(routing["cast_script"]), "run", stage["scene"], args.directory, effective_task,
                   "--to", cand["member"]]
            if cand["model"]:
                cmd += ["--model", cand["model"]]
            if cand["effort"]:
                cmd += ["--effort", cand["effort"]]
            if args.me:
                cmd += ["--me", args.me]
            if args.allow_dirty:
                cmd.append("--allow-dirty")
            if args.force:
                cmd.append("--force")

            timeout_info = f" (timeout={minutes:g}m, stall={stall_min:g}m)" if minutes else ""
            log_live(f"[sop-dev] 尝试 {idx}/{total}: {fmt(cand)}{timeout_info}")
            before = git_snapshot(args.directory) if writes else None
            if args.dry_run:
                attempt_no = len(trace)
                if attempt_no < len(simulated):
                    kind = simulated[attempt_no]
                    if kind == "guardrail":
                        rc, out, err = 3, "(dry-run guardrail answer preserved)", f"[cast] {sim_msgs.get(kind, '护栏已触发')}"
                    else:
                        rc, out, err = (1 if kind == "precondition" else 2), "", f"[cast] {sim_msgs.get(kind, kind)}"
                else:
                    rc, out, err = 0, "(dry-run answer)", ""
                print(f"[sop-dev][dry-run] {' '.join(cmd)}")
            else:
                env = dict(os.environ)
                if not writes:
                    env["PYTHONDONTWRITEBYTECODE"] = "1"
                if minutes:
                    env["AGENT_CAST_TIMEOUT"] = str(minutes)
                rc, out, err = run_streaming(cmd, env, stall_seconds=float(stall_min or 0) * 60.0)

            if rc == 0:
                receipt = {"stage": args.stage, "primary": primary, "actual": fmt(cand),
                           "switched": bool(trace), "trace": trace, "policy": policy.get("_source")}
                print(f"[sop-dev] stage={args.stage} ({stage['label']}) actual={fmt(cand)} switched={bool(trace)}")
                if trace:
                    print("[sop-dev] fallback_trace=" + " ; ".join(trace))
                print("[sop-dev] receipt=" + json.dumps(receipt, ensure_ascii=False))
                if not args.dry_run:
                    record_run(args.directory, args.stage, cand)
                    clear_cooldown_for(cand)
                print("--- OUTPUT ---")
                print(out.rstrip())
                return 0

            cls, reason = classify_failure(rc, err, patterns)
            trace.append(f"{cand['member']}/{cand['provider']}/{cand['model'] or 'default'} -> {cls}: {reason}")

            if cls in (STOP, PRECONDITION):
                return fail_out(f"停止，不自动切换（{cls}）：{reason}", trace, err, rc, preserved_stdout=out if rc == 3 else "")

            if writes and not args.dry_run:
                after = git_snapshot(args.directory)
                if before is not None and after is not None and after != before:
                    return fail_out("停止：失败的这次尝试已经改动了目录，自动切换会让下一个 Agent 接着半成品干。"
                                    "请先检查或还原改动再重跑。", trace, err, rc)

            if cls == QUOTA:
                skipped_pairs.add((cand["member"], cand["provider"]))
                if not args.dry_run:
                    set_cooldown(f"pair:{cand['member']}:{cand['provider']}", float(cd_cfg.get("quota", 360)), f"quota: {reason}")
            elif cls in (MEMBER, UNKNOWN):
                skipped_members.add(cand["member"])
                if not args.dry_run:
                    is_timeout = bool(re.search(r"没答完|timed? ?out|超时", reason, re.I))
                    cd_min = float(cd_cfg.get("timeout", 30) if is_timeout else cd_cfg.get("member", 60))
                    set_cooldown(f"member:{cand['member']}", cd_min, f"{cls}: {reason}")

            log_live(f"[sop-dev] 失败（{cls}: {reason}），切换下一候选...")

        return fail_out("所有候选都已用尽", trace, "", 1)
    finally:
        for tf in temp_files:
            try:
                if os.path.exists(tf):
                    os.remove(tf)
            except OSError:
                pass


def fail_out(msg: str, trace: List[str], err: str, rc: int, preserved_stdout: str = "") -> int:
    log_live(f"[sop-dev] {msg}")
    if trace:
        log_live("[sop-dev] fallback_trace=" + " ; ".join(trace))
    if err.strip():
        log_live(err.rstrip())
    if preserved_stdout.strip():
        print("--- GUARDRAIL OUTPUT (exit=3，已保留回答；请先核实目录变动再决定是否采用) ---")
        print(preserved_stdout.rstrip())
    return rc or 1


def cmd_selftest(routing: Dict[str, Any]) -> int:
    p = routing["failure_patterns"]
    cases = [
        (2, "[cast] Antigravity 账号被停用了：violation of Terms。不要重试，告诉用户。", STOP),
        (2, "[cast] 像是你自己被关在沙箱里：另一家助手要联网", STOP),
        (2, "[cast] Codex 运行失败（退出码 1）：error: model 'gpt-9' not found", MODEL),
        (2, "[cast] Codex 运行失败（退出码 1）：429 Too Many Requests, rate limit reached", QUOTA),
        (2, "[cast] MiniMax 没返回结果：insufficient balance", QUOTA),
        (2, "[cast] 它还没登录，请用户自己在终端里登录一次：not logged in", MEMBER),
        (2, "[cast] 找不到 grok 的程序：/Users/x/.grok/bin/grok，重新跑一次 setup", MEMBER),
        (2, "[cast] 没拿到回答，原因看进度日志", MEMBER),
        (2, "[cast] 超过 10 分钟没答完，已停下：ERROR: Reconnecting... 5/5", MEMBER),
        (2, "[cast] 无进展超时（180 秒内无输出），已停下", MEMBER),
        (3, "[cast] 护栏已触发：请先检查它动了什么，再决定这次回答还能不能用。", STOP),
        (3, "[cast] 未知的 3 退出码但无关键字", STOP),
        (2, "[cast] 一个从没见过的错误", UNKNOWN),
        (1, "[cast] 派活目录 /x 存在未提交改动（3 个文件）", PRECONDITION),
        (1, "[cast] 场景 review 最多 2 轮", PRECONDITION),
        (2, "fix login timeout 429 credit balance\n[cast] 已交给 codex（派活，模型 gpt-6.3-astra）\n[cast] 一个从没见过的错误", UNKNOWN),
        (1, "the login page returns 429 on quota exceeded\n[cast] 派活目录 /x 存在未提交改动", PRECONDITION),
    ]
    bad = 0
    for rc, err, want in cases:
        got, reason = classify_failure(rc, err, p)
        ok = got == want
        bad += not ok
        print(f"{'PASS' if ok else 'FAIL'}  want={want:<12} got={got:<12} reason={reason!r}")

    # Test cooldown demotion
    future = time.time() + 3600
    cd = {"pair:minimax:zhipu": {"until": future, "reason": "quota: 429"}}
    cands, notes = build_candidates(routing, ["codex", "zcode", "dsh", "minimax"], "review",
                                    routing.get("default_policy", {}), avoid_members=["codex"],
                                    avoid_providers=["openai"], cooldowns=cd)
    cd_ok = bool(cands) and cands[0]["member"] != "codex" and any("冷却降权" in n for n in notes)
    bad += not cd_ok
    print(f"{'PASS' if cd_ok else 'FAIL'}  cooldown demotion -> first={cands[0]['member'] if cands else None}")

    # Test Gemini third-party compliance guard
    bad_ok = violates_gemini_compliance("opencode", "google", "gemini-2.5-pro", routing) is True
    good_ok = violates_gemini_compliance("antigravity", "google", "gemini-2.5-pro", routing) is False
    comp_ok = bad_ok and good_ok
    bad += not comp_ok
    print(f"{'PASS' if comp_ok else 'FAIL'}  gemini compliance guard -> block_3p={bad_ok} allow_official={good_ok}")

    total = len(cases) + 2
    print(f"{total - bad}/{total} passed")
    return 1 if bad else 0


def main() -> int:
    routing = load_json(ROUTING_PATH)
    available = detect_available_members(Path(os.path.expanduser(routing["cast_config"])))
    stages = list(routing["stages"].keys())

    parser = argparse.ArgumentParser(description="sop-dev: SOP wrapper for agent-cast.")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--to", help="首选成员（显式指定后不再做交叉审查避让与冷却降权）")
        p.add_argument("--tier", choices=["high", "fast"])
        p.add_argument("--model")
        p.add_argument("--effort")
        p.add_argument("--avoid", help="额外避开的成员，逗号分隔")
        p.add_argument("--providers", help="本次只允许的服务商，逗号分隔（覆盖项目策略）")
        p.add_argument("--no-cooldown", action="store_true", help="忽略冷却状态，按原始顺位尝试")
        p.add_argument("--me", help="当前宿主成员名（未传时自动从环境变量识别）")

    p_plan = sub.add_parser("plan", help="只看候选与降级顺序，不调用")
    p_plan.add_argument("stage", choices=stages)
    p_plan.add_argument("directory", nargs="?", help="目标目录（用于读取项目策略与上次开发记录）")
    common(p_plan)

    p_run = sub.add_parser("run", help="执行一个环节，失败时按规则自动切换")
    p_run.add_argument("stage", choices=stages)
    p_run.add_argument("directory")
    p_run.add_argument("task", help="任务描述或任务文件路径")
    common(p_run)
    p_run.add_argument("--scope", help="限定 review/verify 的 diff 子路径（相对目标目录）")
    p_run.add_argument("--files", help="限定 review/verify 仅包含指定文件（逗号分隔，相对目标目录）")
    p_run.add_argument("--allow-dirty", action="store_true")
    p_run.add_argument("--force", action="store_true")
    p_run.add_argument("--timeout", type=float, help="单次尝试最多等几分钟（覆盖环节默认值）")
    p_run.add_argument("--stall-timeout", type=float, help="进度日志多少分钟无新输出即判卡死（0 关闭，默认 3）")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--simulate", help="dry-run 时依次模拟失败类型，如 quota,model,member,guardrail")

    p_cd = sub.add_parser("cooldown", help="查看或清除冷却状态")
    p_cd.add_argument("action", nargs="?", choices=["show", "clear"], default="show")

    p_probe = sub.add_parser("probe", help="探查本机所有可用 CLI Agent 工具的完整模型列表并校验 routing.json")
    p_probe.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_probe.add_argument("--save", action="store_true", help="将探查结果保存到 ~/.config/sop-dev/inventory.json")

    sub.add_parser("selftest", help="离线自测失败分类、冷却降权与合规守卫")

    args = parser.parse_args()
    if args.subcmd == "selftest":
        return cmd_selftest(routing)
    if args.subcmd == "probe":
        return cmd_probe(args, routing, available)
    if args.subcmd == "cooldown":
        return cmd_cooldown(args)
    if args.subcmd == "plan":
        return cmd_plan(args, routing, available)
    return cmd_run(args, routing, available)


if __name__ == "__main__":
    sys.exit(main())
