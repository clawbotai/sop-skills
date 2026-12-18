#!/usr/bin/env python3
"""sop-dev 命令行入口。"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from sop_core.git_scope import git_snapshot, scoped_task
from sop_core.probe import cmd_probe, detect_available_members
from sop_core.routing import (
    MEMBER, MODEL, PRECONDITION, QUOTA, STOP, UNKNOWN, build_candidates,
    classify_failure, compliance_signal, detect_host_member, resolve_policy, violates_gemini_compliance,
)
from sop_core.runner import log_live, run_streaming
from sop_core.state import (
    COOLDOWNS_PATH, clear_cooldown_for, load_active_cooldowns, load_json, load_routing,
    previous_run, record_run, set_cooldown,
)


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


def select_candidates(args, routing, available, default_models):
    policy = resolve_policy(routing, args.directory, args.providers)
    avoid_m, avoid_p = stage_avoid(args, routing)
    cooldowns = load_active_cooldowns()
    # 本机未安装工具时仍可离线预览路由，正式运行必须使用已发现的成员。
    if not available and (args.subcmd == "plan" or args.dry_run):
        available = [e["member"] for tier in routing["tiers"].values() for e in tier]
    cands, notes = build_candidates(
        routing, available, args.stage, policy, args.to, args.tier,
        args.model, args.effort, avoid_m, avoid_p,
        cooldowns=cooldowns, ignore_cooldown=args.no_cooldown, default_models=default_models,
    )
    return policy, cands, notes


def cmd_plan(args: argparse.Namespace, routing: Dict[str, Any], available: List[str], default_models) -> int:
    policy, cands, notes = select_candidates(args, routing, available, default_models)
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


def cmd_run(args: argparse.Namespace, routing: Dict[str, Any], available: List[str], default_models) -> int:
    policy, cands, notes = select_candidates(args, routing, available, default_models)
    for n in notes:
        log_live(f"[sop-dev] {n}")
    if not cands:
        log_live("[sop-dev] ERROR: 没有可用候选（服务商策略过滤后为空，或成员未安装）")
        return 2

    stage = routing["stages"][args.stage]
    with scoped_task(args.directory, args.task, args.scope, args.files, stage.get("scoped_diff")) as task:
        return run_candidates(args, routing, policy, cands, task)


def run_candidates(args, routing, policy, cands, effective_task):
    stage = routing["stages"][args.stage]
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
        before = git_snapshot(args.directory) if writes and not args.dry_run else None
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

        if rc == 0 and compliance_signal(err):
            return fail_out("检测到合规停机信号，停止执行", trace, err, 2)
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
            if before is None or after is None:
                return fail_out("无法确认开发目录是否变化，停止自动切换", trace, err, rc)
            if after != before:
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
    routing = load_routing()
    stages = list(routing["stages"].keys())

    parser = argparse.ArgumentParser(description="sop-dev: SOP wrapper for agent-cast.")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--to", help="首选成员（显式指定后不再做交叉审查避让与冷却降权）")
        p.add_argument("--tier", choices=["high", "fast"])
        p.add_argument("--model")
        p.add_argument("--effort")
        p.add_argument("--avoid", help="额外避开的成员，逗号分隔")
        p.add_argument("--providers", help="本次只允许的服务商，逗号分隔（与项目策略取交集）")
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

    p_probe = sub.add_parser("probe", help="探查本机所有可用 CLI Agent 工具的模型列表并校验 routing.json")
    p_probe.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_probe.add_argument("--save", action="store_true", help="将探查结果保存到 ~/.config/sop-dev/inventory.json")

    sub.add_parser("selftest", help="离线自测失败分类、冷却降权与合规守卫")

    args = parser.parse_args()
    if args.subcmd == "selftest":
        return cmd_selftest(routing)
    if args.subcmd == "cooldown":
        return cmd_cooldown(args)
    config = load_json(Path(os.path.expanduser(routing["cast_config"])), {})
    available = detect_available_members(config)
    if args.subcmd == "probe":
        return cmd_probe(args, routing, available)
    scene = routing["stages"][args.stage]["scene"]
    settings = (config.get("scenes", {}).get(scene) or {}).get("set") or {}
    default_models = {member: (settings.get(member) or {}).get("model") or info.get("model")
                      for member, info in config.get("members", {}).items()}
    if args.subcmd == "plan":
        return cmd_plan(args, routing, available, default_models)
    return cmd_run(args, routing, available, default_models)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        log_live(f"[sop-dev] {exc}")
        sys.exit(2)
