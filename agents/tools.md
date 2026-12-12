# 开发协作工具

| 工具 | 何时使用 | 入口与依赖 |
| --- | --- | --- |
| Herdr | 核对 lead、docs、dev 的面板和会话，派单或收取回执 | 在已启用 Herdr 的环境运行 `herdr agent list`、`herdr pane list` 和 `herdr pane read`。现场操作说明由 `herdr --skill` 提供 |
| Herdr 协作守候 | 派单时安排 `completion`；异常中断且一次重试无效时按条件启动 `reconnect` | 本机守候手册列明启动条件和状态。结束本轮前确认守候已生效；唤醒后核对原 pane 和任务回执 |
| FAswitch | 启动主控 Codex CLI 时选用所有者配置的档案 | 本机工具。按[协作规范](../memory/workbuddy-collaboration.md)核对启动后的登录、模型和连接 |
| Codex 用量观察钩子 | 核对本项目的工具使用情况 | 本机 `.codex/hooks.json` 和 `.codex/hooks/budget-guard.ps1`；`PreToolUse` 记录工具名与允许结果。计费和额度以实际用量为准 |
| 笔记治理检查 | 运行解析测试，校验链接、部署日志索引和知识图谱 | 在仓库根目录运行 `python -B tools/note-governance/verify.py`。改动 `notes/` 时另跑严格模式，并对照离机证据登记，按[文档同步与链接维护规范](../notes/02-工程规范边界与验收治理/项目工程规范/01-文档与目录治理/03-文档同步与链接维护规范.md)判定结果。工具说明见[笔记治理工具](../tools/note-governance/README.md)。 |
| 本地后端与 Docker | 启动本机后端或管理开发依赖前 | [home-dev 开发入口](../stages/02-backend/deploy/home-dev/README.md)，先选本机后端或远端 API 模式 |

Herdr pane ID、agent 会话身份、模型和健康检测地址以当次环境为准。公开检出可用版本化的治理入口和检查器。本机钩子、守候工具及其运行状态依赖对应环境，其中守候状态见工具说明。
