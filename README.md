# sop-skills

通用 SOP（Standard Operating Procedure）工作流技能仓库，将高频研发与协作流程沉淀为可复用、可编排的 AI Agent Skills。

## 目录结构

```text
sop-skills/
├── install.sh              # 一键同步所有 skills 和配套 scenes 到本机
├── tests/                  # 标准库离线回归测试
└── skills/
    └── sop-dev/            # 研发四环节 SOP 编排（调研 → 开发 → Review → 验证）
        ├── SKILL.md
        ├── routing.json    # 分环节路由与 high / fast 模型池配置
        ├── sop_cast.py     # 唯一命令行入口
        ├── sop_core/       # 路由、子进程、状态、Git 范围、模型探查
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
./install.sh --dry-run
./install.sh
```

脚本会自动完成以下流程：
- **检查并默认安装 `agent-cast`**：若本机未安装 `agent-cast`，自动从官方仓库（`https://github.com/KKKKhazix/khazix-skills`）安装到 `~/.agents/skills/agent-cast`、软链到各 Agent 工具目录，并执行 `cast.py setup`（如无配置）与 `cast.py show` 检查可用性（可用 `--skip-agent-cast` 跳过或 `--agent-cast-repo` 指定源）
- `skills/<name>` 同步到主目录 `~/.agents/skills/<name>`
- 自动软链到本机已安装的各 Agent 工具目录（`~/.gemini/config/skills`、`~/.codex/skills`、`~/.claude/skills`、`~/.zcode/skills`、`~/.dsh/skills`、`~/.workbuddy/skills`、`~/.codebuddy/skills`、`~/Doubao/skills`）
- `skills/<name>/scenes/*` 同步到 `~/.config/agent-cast/scenes/`

安装脚本使用 Bash 和 Python 3.9+ 标准库。先用 `./install.sh --dry-run` 查看计划，预览不会写文件或启动探查。相同内容和已指向目标的软链会跳过。主技能目录、工具目录下的同名项或场景文件不一致时，脚本在写入前停止。确认要升级或替换后可用 `./install.sh --force`，每个冲突项先改名为 `*.bak.<timestamp>`。两项可组合预览备份计划。

同步后自动执行 `probe --save`，结果写到 `~/.config/sop-dev/inventory.json`。单个成员超时或退出失败不影响其他成员。发现条款违规或账号停用时停止探查并返回非零退出码。实际派发需要另行配置 `agent-cast` 和成员工具，部分工具探查会联网。

## 配置和边界

- 默认使用 `skills/sop-dev/routing.json`。本机 `~/.config/sop-dev/routing.json` 的同名顶层字段优先，嵌套对象和数组整项替换。例如只设置 `{"cast_script":"~/tools/agent-cast/cast.py"}` 即可换入口，安装不会改动本机覆写文件。
- 项目 `.sop-dev.json` 和 `--providers` 只能缩小允许范围。`allowed_providers` 为 `null` 时本层不限，为 `[]` 时禁止全部。禁止列表合并生效。Google 系模型仅允许通过 `antigravity` 和 `gemini` 两个成员标识，需自行确保其命令指向官方工具。
- `review` 和 `verify` 在 Git 子目录或传入 `--files`、`--scope` 时只附限定范围的补丁。范围为空、越界或 Git 出错均会停止。补丁裁剪只控制附加内容，不限制成员读取目录。
- 验收场景的 `access: read` 和 `exec: false` 通过提示词约束和事后护栏检查落实，无法提供操作系统级只读沙箱，也不会撤销已发生的写入。需要强隔离时请单独配置系统权限或沙箱。

## 自测

```bash
bash -n install.sh
python3 -m unittest discover -s tests -v
python3 skills/sop-dev/sop_cast.py selftest
```

## License

[MIT](LICENSE)
