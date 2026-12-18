---
name: sop-dev
description: >-
  研发标准作业流程（SOP）编排技能（sop-dev / sop-cast）：在 agent-cast 之上提供「调研 → 开发 → Review → 验证」四环节标准化调度，
  支持按环节指定不同 Agent 与模型档位（高级模型 / 快速模型），并在模型或 Agent 无额度/不可用时自动跨模型、跨 Agent 及自动降级到快速模型继续执行。
  当用户说“走 sop-dev”“按 SOP 做”“调研+开发+review+验证”，或需要分环节指定高级/快速模型与不同 Agent 协作时使用。
---

# `sop-dev` — 研发四环节 SOP 编排

在 `agent-cast` 之上封装的标准研发流程：**调研 → 开发 → Review → 验证**。路由与切换规则在 `routing.json`，由 `sop_cast.py` 执行，专属验收场景位于 `~/.config/agent-cast/scenes/verify.md`。

安装前运行 `./install.sh --dry-run` 预览，已有正确软链直接跳过。发现不同内容或其他目标时整批停止，确认升级可用 `./install.sh --force` 先备份到 `*.bak.<timestamp>`。安装后自动执行 `probe --save`。本机 `~/.config/sop-dev/routing.json` 优先覆盖仓库默认 `routing.json` 中的同名顶层字段，嵌套对象和列表整体替换。

## 1. 合规红线（尤其是 Antigravity / Gemini）

- 仓库只允许 `allowed_gemini_members` 中的官方成员标识 `antigravity`、`gemini` 使用 Google、Gemini、Antigravity 模型。配置可继续缩小范围。守卫检查服务商、模型名及可见的场景和成员默认模型，不验证二进制来源。请核实成员命令，不得将官方登录态或凭据桥接给第三方，也不得轮换账号规避限额。
- **合规停机**：一旦遇到 `violation of Terms`、`PERMISSION_DENIED`、账号停用/封禁等信号，**立即停止、不自动切换、第一时间告知用户**。

## 2. 四环节默认路由与双轨验证

| 环节 (`stage`) | 职责 | 默认优先 | 档位 | `agent-cast` 场景 |
| :--- | :--- | :--- | :--- | :--- |
| `research` 调研 | 只读调研、厘清边界与方案 | 当前宿主自己做；需要外部视角时走高级池 | `high` | `plan` |
| `dev` 开发 | 按调研结论写代码和测试 | `codex` → `minimax` → `zcode` | `high` | `work` |
| `review` Review | 交叉审查改动 | **自动避开 `dev` 成员及当前宿主**，`minimax` 优先 | `high` | `review` |
| `verify` 验证 | **双轨验证**：见下方规则 | 宿主跑命令 + 快速模型只读核对（`minimax` / `zcode`） | `fast` | `verify` |

### 双轨验证（避免测试临时文件撞只读护栏）

`access: read` 和 `exec: false` 是提示词约束与事后护栏，不能提供操作系统级只读沙箱，也不会回滚改动。强隔离需另行限制进程权限。

1. **轨道 A（宿主实跑测试/构建命令）**：`node --test`、`pytest`、`go test`、构建与部署检查等命令，**直接由当前宿主执行**，拿到真实退出码和摘要输出。
2. **轨道 B（快速模型独立核验）**：将验收清单 + 轨道 A 实测输出写入 `sop_verify.md`，调用 `sop_cast.py run verify`（只读且不执行项目代码），由快速模型核对改动是否达标、测试是否覆盖关键路径、文档与临时文件是否遗留。

## 3. 自动切换、无进展超时与精准 Diff

- **实时进度 + 无进展超时**：`sop_cast.py` 实时向 `stderr` 输出当前尝试、进度日志路径与切换原因；若进度日志连续 **3 分钟**（`dev` 为 5 分钟，可用 `--stall-timeout` 调整）无新输出，自动终止当前尝试并切换下一候选。
- **自动避开当前宿主**：`review` 环节自动识别环境变量（`CODEX_THREAD_ID`、`CLAUDECODE`、`ANTIGRAVITY_CONVERSATION_ID`），即使宿主自己做完 `dev` 没传 `--avoid`，也自动把当前宿主排到末尾。
- **精准 diff 裁剪**：在 `review` / `verify` 环节，遇到大型仓库子目录自动按子目录裁剪 diff；若仓库原本就有无关的未提交改动，传 `--files <f1,f2>` 即可只导出指定文件的 diff，也可以传 `--scope 子目录`。两项同时使用时文件须属于该子目录，路径均相对目标目录，按字面量处理。拒绝绝对路径、`..`、Git 路径魔术前缀和越界链接。未跟踪链接、非常规文件及大于 200,000 字节的未跟踪文件会跳过并提示。没有可审改动或 Git 出错即停止。裁剪只限制附加的补丁。
- **失败分级判定**（合规信号优先检查标准错误，普通失败按 `[cast]` 报错与退出码判断）：
  - `stop`（条款违规、`PERMISSION_DENIED`、账号停用、沙箱拦截、只读护栏退出码 3）：**立即停止，不切换**；退出码 3 时保留已生成的 `stdout`。
  - `precondition`（退出码 1，脏目录/超轮数）：停止并提示前置条件。
  - `model`：按顺序尝试下一候选。
  - `quota`（429/限流/余额不足）：跳过该「成员 + 服务商」，冷却 **6 小时**。
  - `member` / `unknown`（未登录/程序缺失/超时/无进展）：跳过该成员，超时冷却 **30 分钟**，其余 **60 分钟**。
- **开发半成品保护**：`dev` 失败时比较 HEAD、暂存区和已修改或未跟踪文件的 SHA-256 指纹。即使使用 `--allow-dirty`，发现内容变化或任一快照失败也停止切换。

## 4. 服务商白名单

在项目目录（或其上级目录）放 `.sop-dev.json` 限制代码可发往的服务商：
```json
{ "allowed_providers": ["openai", "zhipu"], "blocked_providers": [] }
```
默认策略、最近的项目策略与 `--providers a,b` 取交集，`blocked_providers` 取并集并优先拒绝。`null` 表示本层不限，`[]` 禁止全部。有服务商限制时，`--model` 必须在所选成员的路由中登记。过滤后无候选直接报错。

## 5. 首次使用自检与执行步骤

0. **前置依赖 `agent-cast` 检查与首次探查**：
   - 先检查 `~/.agents/skills/agent-cast/cast.py`（或 `~/.gemini/config/skills/agent-cast/cast.py`）是否存在；若未安装，帮助用户从官方仓库默认安装到 `~/.agents/skills/agent-cast`（`git clone --depth 1 https://github.com/KKKKhazix/khazix-skills.git` 取 `agent-cast/` 目录），再依次执行 `cast.py setup` 与 `cast.py show` 确认可用。
   - 若本机尚无 `~/.config/sop-dev/inventory.json`（例如未通过 `install.sh` 安装），**执行一次** `python3 ~/.agents/skills/sop-dev/sop_cast.py probe --save`，查看每个成员的探查状态。仅 `ok`（工具明确列出模型）能提示失效。`cached_only` 仅有本地缓存或配置，`unsupported` 未返回可解析的清单，`failed` 探查失败且无本地清单。超时或非零退出会记录错误并继续，合规信号会标记 `compliance_stop`、立即停止并报错。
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
- 探查本机所有已安装 CLI Agent 的模型信息并落盘：`sop_cast.py probe --save [--json]`
- 查看/清除冷却状态：`sop_cast.py cooldown [clear]`
- 离线自测：`sop_cast.py selftest`
