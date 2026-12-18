---
name: sop-dev
description: >-
  研发标准作业流程（SOP）编排技能（sop-dev / sop-cast）：在 agent-cast 之上提供「调研 → 开发 → Review → 验证」四环节标准化调度，
  支持按环节指定不同 Agent 与模型档位（高级模型 / 快速模型），并在模型或 Agent 无额度/不可用时自动跨模型、跨 Agent 及自动降级到快速模型继续执行。
  当用户说“走 sop-dev”“按 SOP 做”“调研+开发+review+验证”，或需要分环节指定高级/快速模型与不同 Agent 协作时使用。
---

# `sop-dev` — 研发四环节 SOP 编排

在 `agent-cast` 之上封装的标准研发流程：**调研 → 开发 → Review → 验证**。路由与切换规则在 `routing.json`，由 `sop_cast.py` 执行，专属验收场景位于 `~/.config/agent-cast/scenes/verify.md`。

## 1. 四环节默认路由与双轨验证

| 环节 (`stage`) | 职责 | 默认优先 | 档位 | `agent-cast` 场景 |
| :--- | :--- | :--- | :--- | :--- |
| `research` 调研 | 只读调研、厘清边界与方案 | 当前宿主自己做；需要外部视角时走高级池 | `high` | `plan` |
| `dev` 开发 | 按调研结论写代码和测试 | `codex` → `zcode` → 其他 | `high` | `work` |
| `review` Review | 交叉审查改动（自动限定子目录 diff） | **自动避开 `dev` 实际用过的成员和服务商**，`zcode` 优先 | `high` | `review` |
| `verify` 验证 | **双轨验证**：见下方规则 | 宿主跑命令 + 快速模型只读核对（`minimax` / `zcode`） | `fast` | `verify` |

### 双轨验证（避免测试临时文件撞只读护栏）
1. **轨道 A（宿主实跑测试/构建命令）**：`node --test`、`pytest`、`go test`、构建与部署检查等会产生临时文件/缓存的命令，**直接由当前宿主执行**，拿到真实退出码和摘要输出。
2. **轨道 B（快速模型独立核验）**：将验收清单 + 轨道 A 实测输出写入 `sop_verify.md`，调用 `sop_cast.py run verify`（使用只读且不执行项目代码的 `verify` 场景），由快速模型核对改动是否达标、测试是否覆盖关键路径、文档与临时文件是否遗留。

## 2. 自动切换、实时进度与熔断冷却

- **实时进度**：`sop_cast.py` 会实时向 `stderr` 输出当前尝试编号、目标成员/模型、`cast.py` 进度日志路径与切换原因，不再静默等待。
- **子目录 diff 自动裁剪**：在 `review` / `verify` 环节，如果传入的是大型 Git 仓库的**子目录**（或传了 `--scope <路径>`），脚本会自动生成仅含该子目录的 `.diff`，避免把父仓库无关改动塞进审查上下文。
- **失败分级判定**（只看 `agent-cast` 自己的 `[cast]` 报错与退出码，不扫描模型正文）：
  - `stop`（账号停用、违反条款、`PERMISSION_DENIED`、沙箱拦截、只读护栏退出码 3）：**立即停止，不切换**；若为退出码 3（只读护栏）且模型已生成回答，**保留并输出已生成的 `stdout`** 供核实复用。
  - `precondition`（退出码 1，如脏目录、超出轮数）：停止并提示前置条件。
  - `model`（模型不存在/不支持）：仅换同一成员的下一模型。
  - `quota`（429、限流、余额/额度不足）：跳过该「成员 + 服务商」，并写入 **6 小时冷却**。
  - `member` / `unknown`（未登录、程序缺失、超时/未答完、未知错误）：跳过该成员，超时写 **30 分钟冷却**，其余写 **60 分钟冷却**。
- **冷却降权**：处于冷却期的候选会被自动排到队列末尾（不删掉，全失败时仍可兜底；加 `--no-cooldown` 可忽略冷却）。
- **开发半成品保护**：`dev` 环节失败时若已改动目录，不自动切换，避免半成品污染。

## 3. 服务商白名单

在项目目录（或其上级目录）放 `.sop-dev.json` 限制代码可发往的服务商：
```json
{ "allowed_providers": ["openai", "zhipu"], "blocked_providers": [] }
```
单次调用可用 `--providers a,b` 覆盖；过滤后无候选时直接报错。

## 4. 执行步骤

1. **确定环节**：默认四步全跑；按用户要求裁剪或覆写（`--to` / `--tier` / `--model` / `--effort` / `--avoid` / `--providers` / `--scope` / `--timeout` / `--no-cooldown`）。
2. **写任务单**：把目标、不要动的、上一步结论/实测证据、验收标准写进 `<Artifact Directory>/scratch/sop_<stage>.md`。
3. **执行**：
   ```bash
   python3 ~/.gemini/config/skills/sop-dev/sop_cast.py run <stage> "<目录>" "<任务文件>" [选项]
   ```
   `dev` 要求目录干净（建议用 `git worktree`）；确需在脏目录继续才加 `--allow-dirty`。
4. **交接与汇报**：按 `[sop-dev] receipt=` 如实汇报每个环节实际使用的成员/模型、切换轨迹与核实结论。

## 5. 辅助命令

- 查看候选顺序（含避让与冷却状态）：`sop_cast.py plan <stage> [目录]`
- 查看/清除冷却状态：`sop_cast.py cooldown [clear]`
- 离线自测：`sop_cast.py selftest`
- 模拟切换与护栏保留输出：`sop_cast.py run dev <目录> <任务> --dry-run --simulate quota,model,guardrail`
