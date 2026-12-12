# 可复用工程技能

按本次任务挑选技能。每个分类下的技能目录都可独立迁移，包含入口 `SKILL.md` 和所需的参考文件。可以把整个技能目录放到目标工具约定的技能位置，也可以在任务里直接提供 `SKILL.md` 的路径并让 Agent 使用。目标仓库的规范决定环境、技术栈、权限和验收标准。

## 工程协作

| 我想做什么 | 技能 |
| --- | --- |
| 建立或整理文档库，设计导航与事实源，配置自动检查 | [maintain-engineering-docs](工程协作/maintain-engineering-docs/SKILL.md) |
| 让多个 Agent 并行修改、续接和交付 | [coordinate-agent-delivery](工程协作/coordinate-agent-delivery/SKILL.md) |
| 判断交付是否达到验收条件、复用现成证据 | [verify-engineering-deliverables](工程协作/verify-engineering-deliverables/SKILL.md) |
| 搭建本地或远程开发依赖，拆开开发和生产环境 | [separate-development-environments](工程协作/separate-development-environments/SKILL.md) |
| 从完整内部仓库准备公开源码与历史 | [prepare-public-repository](工程协作/prepare-public-repository/SKILL.md) |

## 发布与运行

| 我想做什么 | 技能 |
| --- | --- |
| 用可核验的构建产物发布，明确失败和回退边界 | [release-with-rollback](发布与运行/release-with-rollback/SKILL.md) |
| 设计和验证应用、数据库及运行工件的备份恢复 | [verify-backup-recovery](发布与运行/verify-backup-recovery/SKILL.md) |
| 为持续写入建立留存、清退和容量验收机制 | [govern-data-retention](发布与运行/govern-data-retention/SKILL.md) |
| 定位跨服务故障并区分当前恢复与历史补账 | [triage-service-incidents](发布与运行/triage-service-incidents/SKILL.md) |
| 让业务和监控告警可靠地送达目标接收端 | [deliver-operational-alerts](发布与运行/deliver-operational-alerts/SKILL.md) |

## 数据与模型

| 我想做什么 | 技能 |
| --- | --- |
| 修复消息积压、重复、漏处理、乱序或确认边界 | [build-reliable-event-ingestion](数据与模型/build-reliable-event-ingestion/SKILL.md) |
| 生成可复现的演示、回归或训练数据 | [simulate-operational-data](数据与模型/simulate-operational-data/SKILL.md) |
| 验证候选模型并安全试用、切换或回退 | [validate-model-promotions](数据与模型/validate-model-promotions/SKILL.md) |

## 产品与智能体

| 我想做什么 | 技能 |
| --- | --- |
| 开发运行观测、统计报表与重状态的业务界面 | [design-operational-dashboards](产品与智能体/design-operational-dashboards/SKILL.md) |
| 把 Web 应用交付为桌面或移动客户端 | [ship-cross-platform-clients](产品与智能体/ship-cross-platform-clients/SKILL.md) |
| 让助手基于可信事实、来源与准确的查询范围回答 | [build-grounded-assistants](产品与智能体/build-grounded-assistants/SKILL.md) |
| 给助手增加经过审批的业务写操作 | [design-approved-agent-actions](产品与智能体/design-approved-agent-actions/SKILL.md) |
| 接入模型网关，适配流式响应和结构化工具提议 | [integrate-model-providers](产品与智能体/integrate-model-providers/SKILL.md) |

同一任务跨多个主题时，先用对结果负责的技能，再按真实依赖补充。例如排查磁盘增长先用容量治理，证实增长来自消费积压后补用入库可靠性。只为阅读或复核结果时，沿用已有证据与权限范围。
