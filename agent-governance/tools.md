# 开发协作工具

| 工具 | 何时使用 | 入口与依赖 |
| --- | --- | --- |
| Herdr | 核对 lead、docs、dev 的面板和会话，派单或收取回执 | 在已启用 Herdr 的环境运行 `herdr agent list`、`herdr pane list` 和 `herdr pane read`。现场操作说明由 `herdr --skill` 提供 |
| Herdr 协作守候 | 主控完成本轮工作、执行端仍在工作时交给后台等待完成；异常中断且一次重试无效时等待连接信号 | 本地完整工作区 `local-scripts/herdr-watch/README.md`。使用 `completion` 或 `reconnect`；不按固定间隔轮询面板。唤醒后主控核对原 pane 和任务回执 |
| FAswitch | 启动主控 Codex CLI 时选用所有者配置的档案 | 本机工具。按[协作规范](../shared-memory/workbuddy-collaboration.md)核对启动后的登录、模型和连接 |
| Codex 用量观察钩子 | 核对本项目的工具使用情况 | 本机 `.codex/hooks.json` 和 `.codex/hooks/budget-guard.ps1`；`PreToolUse` 记录工具名与允许结果。计费和额度以实际用量为准 |
| 笔记治理检查 | 验证治理文档、笔记链接、部署日志索引和产物索引 | [笔记治理工具](../tools/note-governance/README.md)，仓库根目录运行 `py -3 tools/note-governance/check_notes.py` |
| 本地后端与 Docker | 启动本机后端或管理开发依赖前 | [home-dev 开发入口](../stages/02-backend/deploy/home-dev/README.md)，先选本机后端或远端 API 模式 |

Herdr pane ID、agent 会话身份、模型和健康检测地址以当次环境为准。公开检出可用版本化的治理入口和检查器。本机钩子、守候工具及其运行状态依赖对应环境，其中守候状态见工具说明。
