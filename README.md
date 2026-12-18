# sop-skills

个人 SOP（Standard Operating Procedure）工作流技能仓库，将高频研发与协作流程沉淀为可复用、可编排的 AI Agent Skills。

## 目录结构

```text
sop-skills/
├── install.sh              # 一键同步所有 skills 和配套 scenes 到本机
└── skills/
    └── sop-dev/            # 研发四环节 SOP 编排（调研 → 开发 → Review → 验证）
        ├── SKILL.md
        ├── routing.json    # 分环节路由与 high / fast 模型池配置
        ├── sop_cast.py     # 基于 agent-cast 的调度、流式进度、冷却熔断与子目录 diff 裁剪
        └── scenes/
            └── verify.md   # 配套 agent-cast 专属只读验收场景
```

## 已包含技能

### `sop-dev`
在 `agent-cast` 之上封装的研发四环节 SOP 编排技能：
- **四环节流转**：`research`（调研）→ `dev`（开发）→ `review`（交叉审查）→ `verify`（双轨验证）
- **智能路由与自动降级**：按环节匹配 `high` / `fast` 模型档位，无额度/不可用时自动跨模型、跨 Agent 及降级到快速模型池
- **工程护栏**：实时流式进度、短期冷却熔断、子目录仓库精准 diff 裁剪、开发半成品保护、只读护栏保留已生成输出、项目级服务商白名单（`.sop-dev.json`）

## 安装与同步

```bash
chmod +x install.sh
./install.sh
```

脚本会将：
- `skills/<name>` 同步到主目录 `~/.agents/skills/<name>`
- 自动软链到本机已安装的各 Agent 工具目录（`~/.gemini/config/skills`、`~/.codex/skills`、`~/.claude/skills`、`~/.zcode/skills`、`~/.dsh/skills`）
- `skills/<name>/scenes/*` 同步到 `~/.config/agent-cast/scenes/`

## 自测

```bash
python3 skills/sop-dev/sop_cast.py selftest
```
