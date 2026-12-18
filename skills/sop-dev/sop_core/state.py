"""路由配置、项目策略和本地运行状态。"""

import datetime
import json
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parents[1]
ROUTING_PATH = SCRIPT_DIR / "routing.json"
STATE_DIR = Path.home() / ".config/sop-dev"
RUNS_PATH = STATE_DIR / "runs.json"
COOLDOWNS_PATH = STATE_DIR / "cooldowns.json"
INVENTORY_PATH = STATE_DIR / "inventory.json"
POLICY_FILENAME = ".sop-dev.json"


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_routing() -> Dict[str, Any]:
    routing = load_json(ROUTING_PATH)
    routing.update(load_json(STATE_DIR / "routing.json", {}))
    configured = Path(routing.get("cast_script", "")).expanduser()
    if not configured.is_file():
        for fallback in (
            Path.home() / ".agents/skills/agent-cast/cast.py",
            Path.home() / ".gemini/config/skills/agent-cast/cast.py",
            Path.home() / ".codex/skills/agent-cast/cast.py",
            Path.home() / ".claude/skills/agent-cast/cast.py",
        ):
            if fallback.is_file():
                routing["cast_script"] = str(fallback)
                break
    return routing


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def find_project_policy(directory: str) -> Tuple[Optional[Path], Dict[str, Any]]:
    cur = Path(directory).expanduser().resolve()
    for candidate_dir in [cur, *cur.parents]:
        p = candidate_dir / POLICY_FILENAME
        if p.is_file():
            return p, load_json(p, {}) or {}
    return None, {}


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
