"""候选排序、服务商策略、合规守卫与失败分类。"""

import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .state import find_project_policy

# Informational [cast] lines that must never drive classification.
IGNORED_CAST_LINES = re.compile(r"^(已交给|不要对|.*答完了|追问或复核|已到这个场景的轮数上限|还在等|这个场景要带上改动内容)")


STOP = "stop"
MODEL = "model"
QUOTA = "quota"
MEMBER = "member"
UNKNOWN = "unknown"
PRECONDITION = "precondition"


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


def resolve_policy(routing: Dict[str, Any], directory: Optional[str], cli_providers: Optional[str]) -> Dict[str, Any]:
    layers = [("routing.json:default_policy", routing.get("default_policy", {}))]
    if directory:
        path, project = find_project_policy(directory)
        if path:
            layers.append((str(path), project))
    if cli_providers is not None:
        layers.append(("--providers", {"allowed_providers": [p.strip() for p in cli_providers.split(",") if p.strip()]}))

    allowed = None
    blocked = set()
    for source, layer in layers:
        allow = layer.get("allowed_providers")
        deny = layer.get("blocked_providers") or []
        for values in (allow, deny):
            if values is not None and (not isinstance(values, list) or not all(isinstance(v, str) for v in values)):
                raise ValueError(f"{source} 服务商策略必须是字符串列表或 null")
        if allow is not None:
            allowed = set(allow) if allowed is None else allowed.intersection(allow)
        blocked.update(deny)
    return {"allowed_providers": sorted(allowed) if allowed is not None else None,
            "blocked_providers": sorted(blocked), "_source": " ∩ ".join(name for name, _ in layers)}


def provider_allowed(provider: str, policy: Dict[str, Any]) -> bool:
    allowed = policy.get("allowed_providers")
    return provider not in (policy.get("blocked_providers") or []) and (allowed is None or provider in allowed)


OFFICIAL = {"antigravity", "gemini"}
GOOGLE_MODEL = re.compile("google|gemini|antigravity", re.I)
COMPLIANCE = re.compile(
    r"violation of (?:the )?terms|terms (?:of service|violation)|permission_denied|suspend|suspension|banned|"
    r"(?:account|service).{0,40}(?:disabled|deactivated)|disabled.{0,12}account|违反.{0,10}条款|条款违规|"
    r"(?:账号|帐号|账户|服务).{0,10}(?:停用|封禁|禁用|暂停)", re.I
)


def compliance_signal(text: str) -> Optional[str]:
    match = COMPLIANCE.search(text)
    return match.group(0) if match else None


def violates_gemini_compliance(member: str, provider: str, model: Optional[str], routing: Dict[str, Any]) -> bool:
    allowed = OFFICIAL.intersection(routing.get("allowed_gemini_members", OFFICIAL))
    return member not in allowed and bool(GOOGLE_MODEL.search(provider) or GOOGLE_MODEL.search(model or ""))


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
    default_models: Optional[Dict[str, str]] = None,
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
        if member not in avail:
            return
        provider = entry.get("provider") or routing.get("member_default_provider", {}).get(member, "unknown")
        m = model if model is not None else entry.get("model")
        effective = m or (default_models or {}).get(member)
        if violates_gemini_compliance(member, provider, effective, routing):
            filtered_by_compliance.add(f"{member}/{provider}/{effective or 'default'}")
            return
        if not provider_allowed(provider, policy):
            filtered_by_policy.add(f"{member}/{provider}")
            return
        e = override_effort or effort or entry.get("effort")
        key = (member, provider, m, e)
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
        primary = override_member or next((m for m in prefer if m in avail), None)
        if primary:
            provider = next((e.get("provider") for t in routing["tiers"].values() for e in t
                             if e["member"] == primary and e.get("model") == override_model), None)
            if provider is None and (policy.get("allowed_providers") is not None or policy.get("blocked_providers")):
                return [], [f"服务商策略禁止未登记模型：{primary}/{override_model}"]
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
    signal = compliance_signal(stderr)
    if signal:
        return STOP, signal
    if returncode == 3:
        return STOP, "只读护栏已触发（exit 3）"
    text = "\n".join(cast_lines(stderr))
    for cls in (STOP, MODEL, QUOTA, MEMBER):
        for pat in patterns.get(cls, []):
            m = re.search(pat, text, re.I)
            if m:
                return cls, m.group(0)
    if returncode == 1:
        return PRECONDITION, (text.splitlines() or ["exit 1"])[0][:160]
    if returncode == 2:
        return UNKNOWN, (text.splitlines() or ["exit 2, no [cast] reason"])[0][:160]
    return STOP, f"unexpected exit code {returncode}"
