"""成员发现、模型清单与本地配置探查。"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .routing import compliance_signal
from .state import INVENTORY_PATH, load_active_cooldowns, load_json, save_json


def detect_available_members(cfg: Dict[str, Any]) -> List[str]:
    """Configured agent-cast members whose executable actually exists."""
    available: List[str] = []
    for member_id, info in cfg.get("members", {}).items():
        cmd = info.get("cmd") or []
        if not cmd:
            continue
        exe = os.path.expanduser(cmd[0])
        if shutil.which(exe):
            available.append(member_id)
    return available


def probe_codex_local_models() -> Tuple[List[str], Optional[str]]:
    """Read cached model slugs from ~/.codex/models_cache.json and default model from config.toml."""
    models: List[str] = []
    default_model: Optional[str] = None
    cache_path = Path(os.path.expanduser("~/.codex/models_cache.json"))
    if cache_path.is_file():
        data = load_json(cache_path)
        items = data.get("models", data) if isinstance(data, dict) else data
        if isinstance(items, list):
            for item in items:
                slug = item.get("slug") or item.get("id") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                if isinstance(slug, str) and slug and slug not in models:
                    models.append(slug)
    cfg_path = Path(os.path.expanduser("~/.codex/config.toml"))
    if cfg_path.is_file():
        m = re.search(r'^\s*model\s*=\s*"([^"]+)"', cfg_path.read_text(encoding="utf-8", errors="replace"), re.M)
        if m:
            default_model = m.group(1).strip()
    return models, default_model


def probe_zcode_local_models() -> List[str]:
    """Read configured model IDs from ~/.zcode/v2/provider_config.json (never touches credentials)."""
    models: List[str] = []
    cfg_path = Path(os.path.expanduser("~/.zcode/v2/provider_config.json"))
    if not cfg_path.is_file():
        return models
    data = load_json(cfg_path)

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
    return models


def probe_claude_local_models() -> Optional[str]:
    cfg_path = Path(os.path.expanduser("~/.claude/settings.json"))
    if not cfg_path.is_file():
        return None
    data = load_json(cfg_path)
    if not isinstance(data, dict):
        raise ValueError(f"{cfg_path} 应为 JSON 对象")
    m = data.get("model")
    return m.strip() if isinstance(m, str) and m.strip() else None


def probe_dsh_desktop_models() -> Dict[str, List[str]]:
    """Read model IDs from ~/.dsh/profiles/desktop/cordis.patch.yml (never touches credentials)."""
    patch_path = Path(os.path.expanduser("~/.dsh/profiles/desktop/cordis.patch.yml"))
    text = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else ""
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
        ddata = load_json(dumate_json)
        items = ddata.get("models", ddata.get("data", [])) if isinstance(ddata, dict) else ddata
        if not isinstance(items, list):
            raise ValueError(f"{dumate_json} 缺少模型列表")
        for item in items:
            mid = item.get("id") if isinstance(item, dict) else (item if isinstance(item, str) else None)
            if isinstance(mid, str) and mid and mid not in sections.get("dumate", []):
                sections.setdefault("dumate", []).append(mid)
    return sections


def _options(output, label):
    line = next((line for line in output.splitlines() if line.startswith(label + "：")), "")
    if not line:
        return []
    choices = [item.strip() for item in line.split("：", 1)[1].split("、")]
    # 说明文字或混合格式不能当作权威列表，否则会误报模型失效。
    if any(item.lower() in {"none", "default", "n/a", "unknown", "unsupported", "-"} for item in choices):
        return []
    if not all(re.fullmatch(r'[a-zA-Z0-9_./:+@-]+|\["[^"]+","[^"]+"\]', item) for item in choices):
        return []
    return choices


def probe_member(cast_script, member):
    error = None
    stdout = ""
    try:
        proc = subprocess.run([sys.executable, cast_script, "models", member],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        stdout = proc.stdout
        output = stdout + "\n" + proc.stderr
        if proc.returncode:
            error = f"cast.py models 退出码 {proc.returncode}"
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(part.decode(errors="replace") if isinstance(part, bytes) else part
                           for part in (exc.stdout, exc.stderr) if part)
        error = "cast.py models 超时"
    except OSError as exc:
        output = ""
        error = str(exc)

    signal = compliance_signal(output)
    if signal:
        error = f"合规停机 {signal}"
    models = [] if error else _options(stdout, "模型")
    efforts = [] if error else _options(stdout, "深度")
    source = "cast.py models" if models else "none"
    status = "ok" if models else "unsupported"
    default = None
    sections = {}
    if not signal:
        try:
            if member == "dsh":
                sections = probe_dsh_desktop_models()
                if sections and not models:
                    models = list(dict.fromkeys(m for group in sections.values() for m in group))
                    source = "~/.dsh/profiles/desktop"
            elif not models and member == "codex":
                models, default = probe_codex_local_models()
                if models:
                    source = "~/.codex/models_cache.json"
                elif default:
                    models = [default]
                    source = "~/.codex/config.toml"
            elif not models and member == "zcode":
                models = probe_zcode_local_models()
                if models:
                    source = "~/.zcode/v2/provider_config.json"
            elif not models and member == "claude":
                default = probe_claude_local_models()
                if default:
                    models = [default]
                    source = "~/.claude/settings.json"
        except (OSError, ValueError) as exc:
            error = f"{error + '，' if error else ''}本地配置读取失败 {exc}"
    if status != "ok":
        status = "cached_only" if models else "failed" if error else "unsupported"
    entry = {"status": status, "source": source, "default_model": default, "discovered_models": models,
             "efforts": efforts, "compliance_stop": bool(signal), "error": error}
    if sections:
        entry["desktop_profile_models"] = sections
    return entry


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
    stopped = False
    for member in available:
        entry = probe_member(cast_script, member)
        configured = configured_by_member.get(member, [])
        models = entry["discovered_models"]
        entry["configured_in_routing"] = configured
        entry["stale_in_routing"] = [m for m in configured if entry["status"] == "ok" and m not in models]
        entry["unconfigured_available"] = [m for m in models if m not in configured]
        entry["active_cooldowns"] = [k for k in cooldowns if k == f"member:{member}" or k.startswith(f"pair:{member}:")]
        report[member] = entry
        if entry["compliance_stop"]:
            print(f"[sop-dev] {member} {entry['error']}，停止探查", file=sys.stderr)
            stopped = True
            break

    if args.save:
        payload = {
            "probed_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "available_members": available,
            "members": report,
        }
        save_json(INVENTORY_PATH, payload)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 2 if stopped else 0

    for member, info in report.items():
        cd_tag = f" [冷却中: {', '.join(info['active_cooldowns'])}]" if info["active_cooldowns"] else ""
        print(f"=== {member}{cd_tag} [{info['status']}] ===")
        if info["error"]:
            print(f"  {info['error']}")
        if info["discovered_models"]:
            src_tag = f" (来源: {info['source']})" if info["source"] != "cast.py models" else ""
            print(f"  探查模型 ({len(info['discovered_models'])}){src_tag}: {', '.join(info['discovered_models'])}")
            if info.get("default_model"):
                print(f"  当前默认: {info['default_model']}")
            if info["efforts"]:
                print(f"  支持深度: {', '.join(info['efforts'])}")
            if info["stale_in_routing"]:
                print(f"  [警告] routing.json 中已失效模型: {', '.join(info['stale_in_routing'])}")
        else:
            print("  探查模型: 暂未探查到模型清单")
        if info["configured_in_routing"]:
            print(f"  routing.json 已配: {', '.join(info['configured_in_routing'])}")
        if info.get("desktop_profile_models"):
            for sec, mods in info["desktop_profile_models"].items():
                print(f"  dsh desktop profile ({sec}, {len(mods)}): {', '.join(mods)}")
    if args.save:
        print(f"\n[sop-dev] 已保存本机 CLI 模型清单至 {INVENTORY_PATH}")
    return 2 if stopped else 0
