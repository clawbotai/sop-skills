---
name: sop-dev
description: >-
  研发标准作业流程（SOP）编排技能（sop-dev / sop-cast）：在 agent-cast 之上提供「调研 → 开发 → Review → 验证」四环节标准化调度，
  支持按环节指定不同 Agent 与模型档位（高级模型 / 快速模型），并在模型或 Agent 无额度/不可用时自动跨模型、跨 Agent 及自动降级到快速模型继续执行。
  当用户说“走 sop-dev”“按 SOP 做”“调研+开发+review+验证”，或需要分环节指定高级/快速模型与不同 Agent 协作时使用。
---

# `sop-dev` — 研发四环节 SOP 编排

在 `agent-cast` 之上封装的标准研发流程：**调研 → 开发 → Review → 验证**。路由与切换规则在 `routing.json`，由 `sop_cast.py` 执行，专属验收场景位于 `~/.config/agent-cast/scenes/verify.md`。

## 1. 合规红线（尤其是 Antigravity / Gemini）

- **Gemini 仅允许 3 种官方合规接入方式**：
  1. Antigravity 内置子代理（`pro` / `flash` 档位）；
  2. 本人账号登录的官方 `agy` 或 Gemini CLI；
  3. Google AI Studio / Vertex AI 官方 API Key。
- **严禁**：将 Antigravity / Google OAuth 登录态或凭据复用/桥接到第三方工具（如 `opencode`、`openclaw`、`hermes`、`pi`、`grok` 等），`sop_cast.py` 已内置拦截；严禁通过多账号轮换规避同一服务商限额。
- **合规停机**：一旦遇到 `violation of Terms`、`PERMISSION_DENIED`、账号停用/封禁等信号，**立即停止、不自动切换、第一时间告知用户**。

## 2. 四环节默认路由与双轨验证

| 环节 (`stage`) | 职责 | 默认优先 | 档位 | `agent-cast` 场景 |
| :--- | :--- | :--- | :--- | :--- |
| `research` 调研 | 只读调研、厘清边界与方案 | 当前宿主自己做；需要外部视角时走高级池 | `high` | `plan` |
| `dev` 开发 | 按调研结论写代码和测试 | `codex` → `minimax` → `zcode` | `high` | `work` |
| `review` Review | 交叉审查改动 | **自动避开 `dev` 成员及当前宿主**，`minimax` 优先 | `high` | `review` |
| `verify` 验证 | **双轨验证**：见下方规则 | 宿主跑命令 + 快速模型只读核对（`minimax` / `zcode`） | `fast` | `verify` |

### 双轨验证（避免测试临时文件撞只读护栏）
1. **轨道 A（宿主实跑测试/构建命令）**：`node --test`、`pytest`、`go test`、构建与部署检查等命令，**直接由当前宿主执行**，拿到真实退出码和摘要输出。
2. **轨道 B（快速模型独立核验）**：将验收清单 + 轨道 A 实测输出写入 `sop_verify.md`，调用 `sop_cast.py run verify`（只读且不执行项目代码），由快速模型核对改动是否达标、测试是否覆盖关键路径、文档与临时文件是否遗留。

## 3. 自动切换、无进展超时与精准 Diff

- **实时进度 + 无进展超时**：`sop_cast.py` 实时向 `stderr` 输出当前尝试、进度日志路径与切换原因；若进度日志连续 **3 分钟**（`dev` 为 5 分钟，可用 `--stall-timeout` 调整）无新输出，自动终止当前尝试并切换下一候选。
- **自动避开当前宿主**：`review` 环节自动识别环境变量（`CODEX_THREAD_ID`、`CLAUDECODE`、`ANTIGRAVITY_CONVERSATION_ID`），即使宿主自己做完 `dev` 没传 `--avoid`，也自动把当前宿主排到末尾。
- **精准 diff 裁剪**：在 `review` / `verify` 环节，遇到大型仓库子目录自动按子目录裁剪 diff；若仓库原本就有无关的未提交改动，传 `--files <f1,f2>` 即可只导出指定文件的 diff，无需手动建临时仓库。
- **失败分级判定**（只看 `agent-cast` 自己的 `[cast]` 报错与退出码）：
  - `stop`（条款违规、`PERMISSION_DENIED`、账号停用、沙箱拦截、只读护栏退出码 3）：**立即停止，不切换**；退出码 3 时保留已生成的 `stdout`。
  - `precondition`（退出码 1，脏目录/超轮数）：停止并提示前置条件。
  - `model`：仅换同一成员下一模型。
  - `quota`（429/限流/余额不足）：跳过该「成员 + 服务商」，冷却 **6 小时**。
  - `member` / `unknown`（未登录/程序缺失/超时/无进展）：跳过该成员，超时冷却 **30 分钟**，其余 **60 分钟**。
- **开发半成品保护**：`dev` 失败时若已改动目录，不自动切换。

## 4. 服务商白名单

在项目目录（或其上级目录）放 `.sop-dev.json` 限制代码可发往的服务商：
```json
{ "allowed_providers": ["openai", "zhipu"], "blocked_providers": [] }
```
单次调用可用 `--providers a,b` 覆盖；过滤后无候选时直接报错。

## 5. 首次使用自检与执行步骤

0. **首次使用自动探查**：若本机尚无 `~/.config/sop-dev/inventory.json`（例如未通过 `install.sh` 安装），**先执行一次** `python3 ~/.agents/skills/sop-dev/sop_cast.py probe --save`，完整探查本机已安装 CLI Agent 的可用模型列表，并提示用户 `routing.json` 中是否存在失效模型。
1. **确定环节**：默认四步全跑；按用户要求裁剪或覆写（`--to` / `--tier` / `--model` / `--effort` / `--avoid` / `--providers` / `--scope` / `--files` / `--timeout` / `--stall-timeout` / `--no-cooldown`）。
2. **写任务单**：把目标、不要动的、上一步结论/实测证据、验收标准写进临时任务文件。
3. **执行**：
   ```bash
   python3 ~/.agents/skills/sop-dev/sop_cast.py run <stage> "<目录>" "<任务文件>" [选项]
   ```
4. **最终汇报（必含一行 SOP 回执）**：结束时必须附带一行紧凑回执，如实说明实际成员/模型与切换轨迹：
   ```text
   SOP 回执：Dev=<member/model> | Review=<member/model>[(切换自 X)] | Verify=<member/model>
   ```

## 6. 辅助命令

- 查看候选顺序（含宿主避让、冷却与合规过滤）：`sop_cast.py plan <stage> [目录]`
- 探查本机所有已安装 CLI Agent 的完整模型列表并落盘：`sop_cast.py probe --save [--json]`
- 查看/清除冷却状态：`sop_cast.py cooldown [clear]`
- 离线自测：`sop_cast.py selftest`
